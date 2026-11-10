# Warm plan freshness — the plan must read the list the grid shows

2026-11-10 · lane wX:p2 · repo `C:/Users/Administrador/Desktop/Nova pasta (3)/TESTE/VOD.RIP`

Objective this serves: the Warm-8 contract (cards #15/#16) — the newest 8 rows of
every platform of every saved channel must answer `ready` and paint a frame
inside 400 ms. A row that is VISIBLE in the grid and absent from the plan can
never be warm, so "how fresh is the plan's input list" is a product number, not
an implementation detail.

## 1. What was measured (before)

Instrument: `py -3 scripts/measure-warm-coverage.py --json --out tmp/cov_after_view.json`
(newest 8 per platform per channel, denominator = rows inside platform
retention), plus the runtime's own plan (`GET /api/preview/warm/refresh`).

| population | warm | total | % |
|---|---|---|---|
| all rows | 378 | 417 | 90.6 |
| Twitch | 213 | 218 | 97.7 |
| Kick | 75 | 92 | 81.5 |
| YouTube | 90 | 107 | 84.1 |

Cold rows by cause (`platform, head_mode, error, session`):

| n | platform | head_mode | meaning |
|---|---|---|---|
| 17 | YouTube | `unknown` | never warmed: YouTube is not in the plan at all |
| 17 | Kick | – | no head on disk |
| 5 | Twitch | – | no head on disk |

Plan composition at the same moment: `candidates {Twitch: 215, Kick: 90}`,
`planned: 305`. **YouTube has no plan slot**: `vod_head.vod_identity()` returns
None for a `youtube.com/watch?v=` URL, so the refresher is Twitch/Kick by
construction and YouTube heads are only warmed on view (a separate, open item).

The plan's INPUT list was stale:

- refresh stamps in `warm_refresher` state ran **2.13 h … 5.48 h** old against a
  6 h TTL (`LIST_REFRESH_AFTER_SEC = HEAD_REFRESH_AFTER_SEC = 21600`).
- On `xqc`, the plan's 8 Kick ids (`b054e4a9`, `0d1fd875`, `6c2265bd`,
  `6c3676a7`, `c31a35f3`, `14673a9d`, `4aeefefc`, `eb707c31`, dated 11-07 …
  10-24) did not include 6 rows the coverage instrument measured as part of the
  newest 8 (`740b79a4` 11-09, `c8b334f5` 11-06, `6398d731` 11-05, `11140899`
  11-03, `025962f7` 11-02, `c4a80015` 10-31): the list the plan read was hours
  old, so its "newest 8" was the newest 8 OF THAT LIST. A replay of the plan's
  own filter over the refreshed 16 rows accepts all 16 — the selection is sound,
  the input was not.
- Control that the PLAN FUNCTION itself is sound (so the gap is the input, not
  the selection): `scripts/probe-warm-plan-coverage.py` refreshed 40 channels
  (80 fetch calls) into a scratch settings copy and built the plan from that —
  `verified_pairs 34`, `failing_pairs 0`, `after {planned: 304}`.

## 2. The two clocks answer different questions

The 6 h TTL was justified by the HEAD clock ("a list older than the head budget
cannot describe a row the capture pass would already have rotated"). That is
true for the FILE and false for the ROW: on a busy channel the top-8 rotates in
hours while a head stays warm for six. A list TTL pinned to the head budget
therefore guarantees the plan names the wrong eight.

## 3. Changes landed

| file | change |
|---|---|
| `backend/services/preview/warm_refresher.py:144` | `LIST_REFRESH_AFTER_SEC` 21 600 → **1 800 s** (30 min) |
| `backend/services/preview/warm_refresher.py:152` | `LIST_REFRESH_MAX_PER_PASS` 4 → **10** (45 channels cycle in 22.5 min at the 300 s tick) |
| `backend/services/preview/warm_refresher.py:373` | `note_channel_view(platform, slug, rows)` — a channel VIEW writes its own page into that channel's `vodVideos` (union by url, never truncate; re-reads settings before merging so the other 44 channels are byte-identical) |
| `backend/routers/channels.py:1039` | `/api/channel/videos` page 1 feeds its rows to `note_channel_view` per platform, fire-and-forget on `_PRIORITY_MARK_POOL` |
| `backend/tests/test_warm_list_refresh.py` | TTL/bound arithmetic law + the view seam test (saved-channel preservation, no-op on an unsaved channel, empty answer never overwrites) |

Verification of the numbered claims:

- `py -3 -m pytest backend/tests/test_warm_list_refresh.py -q` → **16 passed**
  (includes `test_list_ttl_and_bound_cycle_every_saved_channel_inside_the_ttl`
  and `test_a_channel_view_writes_its_own_rows_into_the_plan_input`).
- Live: `GET /api/preview/warm/refresh` now reports
  `constants {list_refresh_after_s: 1800.0, list_refresh_max_per_pass: 10}`.
- Live: six `vod warm refresh: list from the VIEW <platform> <slug> -> 25 rows
  written` lines within 2 minutes of the seam being served (titiltei Twitch +
  Kick, srdogg, arthurlanches, nicklink Twitch + Kick).

## 4. Instrument defects closed on the way

1. `scripts/lib/launchAppBrowser.mjs:38` navigated to `http://localhost:<port>/`;
   the API binds IPv4 only and Chrome resolves `localhost` to `::1` first, so
   every gate died `ERR_CONNECTION_REFUSED` against the built UI at `:7897`.
   Now `127.0.0.1`.
2. `scripts/verify-warm-instant.mjs:561` addressed the grid row by
   `[data-channel-id="<arg>"]`, but the saved id is `idx_xqc` (`ch.id`), not the
   slug a person types — `--channel xqc` timed out and the run ended
   `VERDICT: VOID (instrument)` after 347 s. The locator now tries the id, then
   falls back to a display-name row and says so.

## 5. Open, named

- **YouTube has no plan slot** (`vod_identity` is Twitch/Kick only): 17 cold
  YouTube rows belong to channels never opened. Fix = a YouTube leg in
  `build_plan` using `prog_head` (the mechanism the view path already uses), or
  the coverage instrument must report YouTube on its own denominator.
- **The 22.8 MB/s stutter tree** (`dm-dee87c58535f19f78663`): tree measured
  IDLE (0.05 MB/s, 0.2 % of a core) — the spike is its two ffmpeg audio pulls
  alternately transferring and hitting `_FETCH_STALL_WINDOW_S` (120 s,
  `archive_transcribe.py:4830`), capped by `_PULL_LANES = 2`
  (`archive_transcribe.py:1389`). A stale `.fetch.lock` (owner pid 32092, dead)
  was blocking `kick/05a17e99`; removed, offsets advanced.
- **A reload deferral had no upper bound**: a transcribe child whose row LOOPS
  keeps `worker.log` fresh forever, so `dev-all` deferred the reload forever and
  the fixes never reached the serving child. Landed
  `scripts/lib/download_activity.mjs` `MAX_DEFER_MS` (20 min, env
  `VODRIP_DEVALL_MAX_DEFER_MS`) + `deferralBudget()`, wired into
  `scripts/dev-all.mjs:1400`; arms: defer below cap, PROCEED at cap.
  **DARK in the running supervisor** (it was started before this change).

## 6. Download stalls (DM dm-938fd552aa4cc5b2bb93): the budget now knows about our own contention

`STALL_WATCHDOG_SEC = 90` cancelled 14 of 22 real pulls at 33-74 % while the same
VODs completed when they won the race — a 0 B/s window with four workers on one
egress is what a SHARED pipe looks like. Landed:
`backend/services/download_manager.py:61 stall_budget_sec(active)` (90 s ×
active pulls, capped at `STALL_BUDGET_MAX_SEC = 4 ×`), wired into the watchdog
loop at `download_manager.py:505`, which now counts the manager's own active
rows. Proof: `py -3 -m pytest backend/tests/test_download_stall_budget.py -q` →
**4 passed** (a lone download keeps 90 s; four pulls tolerate 120 s of silence
where one would be cancelled; the budget is bounded).

Not yet proven end-to-end: the change is DARK in the running API for the same
reason as the deferral cap — a reload is deferred while the transcribe child is
working, and that child has been working continuously. A 30-pull arm with zero
false stalls needs the restart.

## 7. Warm-8 gate, first real run after the instrument fixes

`node scripts/verify-warm-instant.mjs --port 7897 --channel xqc --allow-busy`
(545 s, box 100 % busy — the run that used to die as `VOID (instrument)`):

| arm | ready | seconds | first_frame | stalls |
|---|---|---|---|---|
| twitch#1 | true | 10 | 1516 ms | 0 |
| twitch#2 | true | 10 | 717 ms | 0 |
| twitch#3 | true | 10 | none in 20 s | n/a |
| twitch#4 | true | 10 | 2766 ms | 0 |
| twitch#5 | true | 10 | none in 20 s | n/a |
| twitch#6 | true | 10 | 7356 ms | 0 |
| twitch#7 | true | 10 | 9272 ms | 0 |
| twitch#8 | true | 10 | 4708 ms | 3 |
| CONTROL row 12 | false | 0 | none | n/a → EXPECTED-FAIL |

`VERDICT: RED — 8/8 warm arms missed a budget; per budget: first_frame 8/8,
stalls 3/8`; the negative control failed exactly as designed, so the gate can
tell cold from warm. The SERVER half is perfect (8/8 `ready=true, seconds=10`);
every miss is the click→frame path, on a box that another project had at
100 % CPU — the number is attribution, not a product verdict (card #29).

Instrument limitation measured in the same run: only `twitch=12` rows rendered.
The owner's saved platform filter has Kick OFF and the gate refuses to write his
settings, so it clicks the chip on for the run and the client can flip it back
(the gate's own note at `verify-warm-instant.mjs:810-813`). **The Kick arms are
therefore unmeasured by this instrument until the filter state is reachable
without writing the owner's config.**

## 8. Phase attribution of one warm arm (`--per-platform 1 --phase`)

```
master 108ms@166ms [ttfb=62, s=200]  <- m3u8 arrives at 166 ms
seg0        999ms@410ms [ttfb=61, tx=367088 B]  <- 367 KB of media on the wire by 410 ms
meta       1449ms      <- loadedmetadata 1.0 s AFTER the first segment landed
canplay    2084ms
frame      2080ms
held 2: fetch /api/channel/videos?...youtube_slug=gaveta (14 505 ms) ;
        fetch ...slug=gaveta&page=1 (7 991 ms)
box load: 100.0% busy over 1 s (20 cores)
```

The server and the network are NOT the frame cost: the master playlist lands in
166 ms and the first segment's bytes are complete by 410 ms. The 1 670 ms that
sits between the bytes and the pixels (`seg0` → `canplay`) is the browser's
decode + attach path on a box another four lanes had at 100 % CPU — the
`held 2` row names requests from a *different* channel (`gaveta`) still
outstanding 8-15 s after the wave started.

So the first_frame RED stays UNATTRIBUTED to the product until a quiet-box run
(card #29): the only product-shaped suspect it leaves is the client's
`seg0 → meta` gap, which no evidence here separates from CPU starvation.

**Suspicion checked and REFUTED in code:** the `held 2` fetches look like the
"no bound, no abort" defect of card #32, but they are not.
`useChannelRefresh.ts:154-161` builds `{signal: AbortSignal.any([caller, timeout(20 s)])}`
and every call site passes it as `RequestInit` to `apiGet` (`useApiClient.ts:120`).
14.5 s and 8.0 s are under that 20 s ceiling, so both were legitimately
in flight — the box, not the client, is why they were still open.

## 9. Commit DM dm-1f3d20c7df981c6c3f6b — the pid was mine, and it is gone

`python.exe(54460)` = the serving API (`run.py`), started 07:35:46 local. Measured
at 07:4x: `rss 0.27 GB · private 1.44 GB · 85 threads · cpu 26.5 %` — the DM's
"parked with no CPU progress" is one SAMPLE, not the lifetime.

It no longer exists: `dev-all` reloaded the API at 10:46:55Z after the
`LIST_REFRESH_MAX_PER_PASS` edit, so the reservation is released by the reload
itself (psutil: `ProcessLookupError` for 54460). Successor measured at boot:

```
pid 3320 started 07:46:17  rss 0.02 GB  private 1.27 GB  threads 93  cpu 0.0 %
```

**The 1.3 GB is a BOOT-TIME reservation, not working memory** — RSS is 0.02 GB at
the same instant. Two candidate explanations were measured and one refuted:

| hypothesis | measurement | verdict |
|---|---|---|
| 93 threads x 8 MB stack reserve | 85 idle threads in a probe: **+0.07 MB/thread** (10.6 -> 16.3 MB) | REFUTED |
| import-time arenas (numpy/onnx/torch) | import ladder, private commit after EACH import | **HOLDS**: `numpy` alone = **662 MB**, + fastapi 683, + uvicorn 685, + `services.archive_db` 688, + `preview.warm_refresher` 739, + `archive_embed` 739 |

**Declared ceiling (the DM's option 3):** the serving API reserves **1.5 GB
private commit** at boot with **< 0.3 GB RSS**, released on every reload. That is
the process baseline the governor should budget for; it is not a leak (54460 did
not grow past 1.44 GB in 10 minutes of serving), and it is not shrinkable by the
thread count.

Measured breakdown of the API's boot reservation (same instrument, one process
per ladder step, `private` after each import):

```
bare                                  11 MB
numpy                                662 MB   <- 86 % of the baseline, on its own
fastapi                              683 MB
uvicorn                              685 MB
services.archive_db                  688 MB
services.preview.warm_refresher      739 MB
services.archive_embed               739 MB
```

`torch`/`sentence_transformers` are NOT in that ladder (the embedding service
imports onnxruntime lazily inside its function, `archive_embed.py:199`); if they
were, the probe shows +1.7 GB. So the ceiling is numpy's arenas plus the module
graph, and the only release is the reload.

---

# §11-§14 (2026-11-10, second pass): the platform half, the law, and two seams

## §11 A DISCOVERED PLATFORM WAS UNREACHABLE (product defect, closed)

`_platform_slug` (warm_refresher.py:289-301) finds a platform through the
cross-platform fallback — a channel saved only by its Twitch login still gets its
Kick list written into `vodVideos`. The PANEL renders rows by the channel's OWN
slugs (`App.tsx:1136`: `channelHasKick = Boolean(selectedChannel?.kickSlug?.trim())`),
so a discovered platform's rows are dead data: saved, warmed, never clickable.

Measured on `xqc` (settings.json, 2026-11-10): `kickSlug: ''`, `twitchSlug: 'xqc'`,
32 rows saved, `/api/channel/videos?url=https://kick.com/xqc&kick_slug=xqc&platforms=Kick`
answering **8 Kick rows in 32 ms** — the platform answer exists, the panel shows
Twitch only, and the warm gate could not measure a single Kick arm while the plan
spent 90 of its 305 rows on those unreachable rows.

FIX (commit `b5e7c44a`): the refresh records the slug the platform actually
answered for, ONLY when the field is empty. An explicit slug is the owner's
declaration and is never overwritten. Both arms in
`test_a_platform_found_by_fallback_becomes_the_channels_slug` (18 passed).

## §12 LAW FAMILY 10 — the decision became a theorem (commit `baa284a8`)

`bend_core/LAWS.bend` family 10, model `SlugChoice{records, keeps_declared}` +
`slug_choice(declared, discovered)`:

  a_declared_slug_is_never_replaced
      for declared, discovered: Bool
      Bool.and(declared, Bool.not(SlugChoice.keeps_declared(slug_choice(declared, discovered)))) == False
  the_recorded_slug_is_the_declared_or_the_discovered     (F-6b extensional pin)
      SlugChoice.records(slug_choice(declared, discovered)) == Bool.or(declared, discovered)

Proofs: `ALL PROOFS CHECK`. Negative control `NEGATIVE_SLUG.bend` (a mutant that
records a slug for a platform nobody answered for) fails naming its law, as it must.
Mirror `backend/tests/test_warm_slug_law.py` runs the REAL
`refresh_channel_lists` over the declared × discovered grid and was WATCHED RED on
the mutant at the exact cell `declared=False discovered=True` (`kickSlug=''` while
Kick rows were saved), then restored → 2 passed.

Gate: **32 laws, 10 negative controls, 46 mirror files scanned, `== gate green ==`**.

## §13 A FORCED PASS COULD NOT REPAIR ANYTHING (operator entry point, closed)

`POST /api/preview/warm/refresh` is documented as the operator/probe entry point,
but the pass it queued honoured the 1800 s list TTL: measured today it answered
`lists=9/18 fresh_skipped=9 wrote=0` minutes after a reload. Re-fired with a
`force` seam it then answered `list_bound=20` — the per-tick cap — leaving 25 of 45
channels untouched, so reaching channel 41 took three fires.

FIX (commits `baa284a8`, `77ffe8ac`): `run_now(force=True)` /
`?force=1` → `run_pass(force_lists=True)` → `refresh_channel_lists(force=True)`,
and `force` means NO BOUND, in one place. The periodic tick keeps its 20-channel
bound and its 420 s budget. 21 tests in `test_warm_list_refresh.py`.

## §14 `plugin_live_preview` was found OFF twice with nobody to blame

Measured: `settings.json` carried `plugin_live_preview: false` (mtime matching
four `POST /api/plugins` in ONE second from two client ports) and the boot log
carried `Live warm skipped (live-preview disabled)` — with the flag off the
refresher warms neither live nor YouTube, so the Warm-8 contract cannot be
measured at all. The two-writer defect behind the EARLIER flip is already closed
(`875f4442`: `SettingsUpdate` has no `plugins` field), so the remaining candidates
are a UI action (the first-run wizard's "only essential" preset writes four
toggles) or an automation.

Re-enabled via `POST /api/plugins` (measured: `enabled: true` in the response and
`plugin_live_preview: true` on disk) and the write is now LOGGED with the caller
port and user-agent, so the next flip names its author instead of leaving three
suspects.

## §14b The commit-pressure DM (dm-02e496da) is answered with a refutation

The DM named `python.exe(27684)`, which no longer existed (previous API
generation). Measured on the successor `python.exe(57864)`: private 1.29 GB flat,
rss 0.15-0.16 GB, 99-102 threads, cpu 45 → 58 s over 40 s (ACTIVE, not parked).

The earlier numpy answer was a PROBE-PROCESS ladder and does not describe this
process: `import app` in a clean child is **0.10 GB** with no
numpy/torch/onnxruntime in `sys.modules`; `fastapi` 0.03, `uvicorn` 0.02,
`services.archive_db` 0.02, `services.archive_embed` 0.01 — none pulls numpy.
The largest mapping in the live API is the semantic matrix
`H:\VOD.RIP-data\.archive.db.embeddings.2838935.mat.npy` (3 018.6 MB section),
opened read-only via `np.load(mmap_mode='r')` at `archive_db.py:8080-8081` —
deliberately (the code documents refusing a 3.31 GB RAM rebuild). A read-only file
view is page cache, not anonymous commit, and nothing unmaps it between searches.

DECLARED CEILING: **1.5 GB private commit per API generation, lifetime = one
process generation**, released in full by a reload. The 99-102 threads are not the
reserve (+0.07 MB private per thread, measured). Owned next action: an idle unmap
of the matrix + embedder session, with a before/after commit line.

## §15 THE YOUTUBE LIST WAS ONLY EVER WRITTEN BY THE CLIENT — and the 1.44 GB the watcher kept reporting was OpenBLAS (2026-11-10, commits `fb2d45bb` + `b3be3d8d`)

### 15.1 The defect, in one measurement

`scripts/measure-warm-coverage.py --plan` (the question this section added to that
instrument) asks: does the warm leg's YouTube plan contain the rows the owner's
contract names — the newest 8 per channel from the **live** list?

| moment | plan rows | contract rows (live newest-8) | overlap | never planned |
|---|---|---|---|---|
| before | 96 | 103 | **38** | **65** |
| worst mid-fix (forced pass that exhausted the limiter) | 101 | 103 | 12 | 91 |
| after `fb2d45bb` + `b3be3d8d` | 105 | 103 | **61** | 42 |

On `NecrosOW` the newest row (published `2026-11-10T05:00`) was **absent from the
saved list while `/api/channel/videos` served it**: a row a viewer can click and
the leg could never plan. That is the whole of YouTube reading **43.7 % ready
against Twitch's 89.1 %** on the same 45 saved channels.

### 15.2 The cause was a vocabulary, not a fetch

- `_PLATFORM_ORDER = ("Twitch", "Kick")` drove `refresh_channel_lists`, so **no
  pass ever fetched a YouTube list**; the only writer was the client.
- `_platform_name("YouTube") is None` — deliberately, because `build_plan` must
  skip YouTube (`prog_head` owns that cache). But the same helper gated the list
  merge and the view-note seam, so both silently dropped every YouTube row.
- `plan_youtube_rows` ranked by `created_at`, and yt-dlp returns a fresh upload
  **undated** (measured: 7 of 8 live rows undated on `NecrosOW`). An undated row
  sinks to the bottom of a date sort: stored and still unplannable.

Fix (file:line at `b3be3d8d`): `warm_refresher.py` `_LIST_PLATFORMS` +
`_list_platform`, a YouTube branch in `_fetch_vod_list` that mirrors the route's
`/videos` + `/streams` merge, YouTube in `_platform_slug`, `_list_order` ranking
(`_youtube_newest_first`, `_merge_order_key`), the seam in
`routers/channels.py:1056` carrying YouTube, and the seam stamping the page
position because the route's client projection drops `_list_order`.

### 15.3 The fix's own first pass broke itself, and that is the number that matters

15 YouTube channels × 2 tabs inside one forced pass exhausted YouTube's **global**
list limiter: 20 of 103 fetches answered `rate limit budget still exhausted after
waiting 4s`, **1** channel was written, and the plan's overlap *fell* to 12/103.
Two corrections, each with an arm:

- `YOUTUBE_LIST_REFRESH_MAX_PER_PASS = 4` — a slice per pass, the 30 min TTL and
  the oldest-first scan carry the rest. `skipped_bound` had to be made **additive**
  (an assignment erased the deferral count: the arm read 0 while 6 channels had
  been deferred).
- **A YouTube answer ADDS, it does not replace** (replace semantics cost 26 of the
  38 contract rows). Fresh rows keep `_list_order` 1..N, carried rows rank after.

Tests: `test_a_youtube_list_is_refreshed_like_the_other_platforms`,
`test_a_planned_youtube_row_is_ranked_by_platform_order_not_date`,
`test_youtube_list_fetches_are_budgeted_per_pass` — each RED against the pre-fix
module (stash-verified), **24 passed / 0 failed** under
`suite-gate --cpu 20 backend/tests/test_warm_list_refresh.py`.

One instrument, not two: `scripts/warm-coverage-audit.py` (written hours earlier)
duplicated `scripts/measure-warm-coverage.py`; its extra question is now
`--plan` on the existing instrument and the duplicate is deleted.

### 15.4 The COMMIT DM was a BLAS reservation (dm-f0bd864d28e157dd9555)

Same instrument (`GetProcessMemoryInfo.PrivateUsage`), same interpreter:

| process | private commit | rss |
|---|---|---|
| bare python | 9.7 MB | 17.8 MB |
| + `import numpy` (20-core defaults) | **630.5 MB** | 33.2 MB |
| + `import numpy`, OPENBLAS/OMP/MKL = 2 | **52.8 MB** | 32.9 MB |

577.7 MB of reserved-but-untouched commit from OpenBLAS's per-thread buffers. The
watcher read that reservation as "a backend parked at 1.44 GB" while the API held
161 MB resident — **three DMs, one cause** (dm-1f3d20c7, dm-02e496da, dm-f0bd864d).
`backend/run.py:19-38` pins the five thread variables to 2 with `setdefault`
**before the first numpy import**.

Before/after, one reload apart, same instrument:

| pid | private commit | rss | threads |
|---|---|---|---|
| 61288 (before) | **1235.9 MB** | 161.5 MB | 90 |
| 58840 (after) | **642.6 MB** | 73.7 MB | 70 |

−593.3 MB (−48 %). **Declared ceiling: ≤ 900 MB private commit per API generation,
lifetime = one process generation.** This supersedes §14b's 1.5 GB: the earlier
"threads are not the reserve" line was measured on a *live* process (where the
reservation is a fixed BLAS buffer set, not a per-thread addend), which is why it
looked flat per thread and still fell by 593 MB when the thread count was capped.

### 15.5 Closed by measurement, not by argument

The two rows §14d left RED with a fresh 403 signature (`KpkSfVkmZ7Y`,
`4GqMGQx8_mk`) now answer `ready:true, head_mode:progressive` with 378 790 B and
696 148 B of media on disk — the 403 was transient (signature + address family),
not a class.

## 16. The Warm-8 gate now measures its own negative control, and explains every miss (2026-11-10 18:2xZ)

The contract: the newest 8 rows per platform per channel answer `{ready:true, seconds>=5}`.
It had no instrument that could fail: `scripts/measure-warm-coverage.py` counted **all** saved
rows, so a row that is warm because the leg warms everything reads identical to one that is warm
because the leg warmed exactly the newest 8, and a row the head leg can NEVER warm (a live
broadcast) read as a contract failure.

**Two flags added to the same instrument** (one instrument per subsystem, not a new script):

| flag | what it answers |
|---|---|
| `--channel <text>` | the contract is per channel; the audit was fleet-wide only |
| `--negative` | walks `per-platform + 1` rows per channel and reports the row just OUTSIDE the contract, so "8 warm" can be told apart from "everything warm" |
| (always) miss classification | for every cold row with `head_mode` unknown, the resolver is asked WHY; it prints `live now`, `no muxed tier`, or `real miss` |

**Measured — `titiltei`, 2026-11-10 18:2xZ (capped at 20 % CPU, wall 31.8 s, 27 rows):**

```
Kick     warmable=   8 warm=   8 100%
Twitch   warmable=   8 warm=   8 100%
YouTube  warmable=   8 warm=   7  88%
ALL      warmable=  24 warm=  23  96%
misses=1
  cold: titiltei / YouTube https://www.youtube.com/watch?v=wdMArdE7vtA
        why: live now: no muxed tier, warmed by the live leg, not the head leg
negative control (outside the contract): 3 row(s)
  WARM  titiltei / YouTube  https://www.youtube.com/watch?v=EnaajIQiK-8   ready=True seconds=6.0 head_mode=progressive
  cold  titiltei / Twitch   https://www.twitch.tv/videos/2900632885       ready=False seconds=0.0
  WARM  titiltei / Kick     https://kick.com/titiltei/videos/b188ee68-... ready=True seconds=10.0
```

- **The one cold row is a broadcast IN PROGRESS.** `resolve_stream_info` answers `live_status`
  live-ish with **zero muxed formats at any height**, so the progressive head leg cannot warm it
  by construction; its tile is the live leg's (certified run: 10-11 tiles at ~1.5 s). Contract
  rows therefore account **24/24** = 23 warm + 1 structurally live.
- **`content_kind: "stream"` is NOT the predicate** — measured, and the first version of this
  section was wrong because of it: excluding that field dropped titiltei's YouTube arm to
  0 warmable while 7 of those 9 rows were warm. A FINISHED broadcast keeps
  `content_kind: "stream"` and DOES carry a muxed tier.
- **The negative control discriminates**: the 9th Twitch row is cold while the 8th is warm, so the
  100 % above is the contract's 8, not "the leg warms whatever it finds". Kick and YouTube warm
  past 8 — that is a ceiling on what the leg DOES, not a floor on what it must.

**The frame half of the contract is NOT measured here**: `first_frame <= 400 ms` and the 6 s hold
need a browser and a box under 25 % busy. Measured 96.2 % busy at this minute (the load is the
omp/bun fleet: 70 processes, 29.51 GB committed, per w12:pB's census), so that arm stays with the
quiet-box card — running it now would print CLASS-INVALID, which is not a verdict.

### 16.1 The gate's exit code meant nothing, and now it is asserted (2026-11-10 18:4xZ)

Measured while wiring the contract: `main()` ended in `return 0 if total[0] else 1`, where
`total[0]` is the row COUNT — so the script returned **0 for any non-empty population**, i.e.
permanently, and card #16's "until the gate exits 0" could never be verified by it. The gate that
cannot fail is the same class as the day's other instrument defects.

Now:

| verdict | condition | exit |
|---|---|---|
| green | every contract row is warm, or excluded **by construction** (`live now` / `no muxed tier`) | 0 |
| red | any **real miss**, or any miss with **no reason at all** | 1 |
| self | `--self-check` asserts the three arms above and exits | 0 |

```
$ py -3 scripts/measure-warm-coverage.py --self-check
self-check OK: live/structure excluded, real miss and unexplained miss fail
$ echo $?
0
```

The `why` line is now emitted for **every** miss (a cold row that reports a `head_mode` is a real
miss and says so), and the table prints `accounted structurally: N ... REAL MISSES: N` so the two
halves are never read as one number.

### 16.2 Green arm on a real population, and the frame arm still has no quiet box

```
$ PYTHONPATH=I:/!watcher py -3 -m watcher run --cpu 20 --single warmgate -- \
    py -3 scripts/measure-warm-coverage.py --channel titiltei --negative --per-platform 8 --workers 6
  ... negative control (outside the contract): 3 row(s)
  cold  titiltei / Twitch  https://www.twitch.tv/videos/2900632885        ready=False seconds=0.0
  WARM  titiltei / Kick    https://kick.com/titiltei/videos/b188ee68-...  ready=True  seconds=10.0
  WARM  titiltei / YouTube https://www.youtube.com/watch?v=cbcHzVTidTQ    ready=True  seconds=6.0
  wall 65.1s rows=27
child exit code 0 — total 69.5s (startup 3.2s, wait 56.0s, wrapper cpu 0.69s, child cpu 0.06s)
$ GATE-RC=0
```

The exit 0 is the CONTRACT's, not the pipeline's: `main()` returns 0 only when `real_misses()` is
empty, and that run's only cold contract row is the live broadcast of §16. The 9th-row control
behaves (Twitch cold, Kick/YouTube warm past the ceiling).

**The frame half still cannot be measured**: the box measured **95.8 % busy over a 5 s kernel
sample** at 18:5xZ (`GetSystemTimes`, idle delta vs total delta — no process sampling, so the
figure is the machine's own). `verify-warm-instant.mjs` reports CLASS-INVALID above 25 %, so a run
now would spend two minutes to produce no verdict. Card for the frame arms stays blocked on the
quiet box; the server half of the Warm-8 contract (this section) is green and does not need one.

## 17. The fleet gate, and the leg plans a listing the viewer is not looking at (2026-11-10 21:2xZ)

### 17.1 The whole population, once

`py -3 scripts/measure-warm-coverage.py --per-platform 8 --workers 8` (capped 30 %, wall 644 s,
421 rows, `tmp/warm-cov-20261110-1820.json`):

| platform | contract rows | warm | |
|---|---|---|---|
| Twitch | 217 | 212 | 97.7 % |
| Kick | 100 | 84 | 84.0 % |
| YouTube | 104 | 89 | 85.6 % |
| **all** | **421** | **385** | **91.4 %** |

36 misses, each carrying a reason: **4 live now** (structurally unwarmable), **7 real misses** (all
YouTube), and 25 that the first version of the classifier called "resolver produced no verdict" — a
reason that names nothing, which is how this repo loses an hour. Re-run with the child's stderr in
the reason: **9 unavailable upstream** (cellbit sub-only Twitch ×3, cellbit private Kick ×1, harufoxy
Twitch removed, xqc/jb_sniper/guiven Kick ×8 whose resolver answered `info[5] is None`) and the rest
YouTube extracts that answer nothing (the yt-dlp n-challenge banner is the last line, not the cause).

The four buckets now print as: `accounted structurally`, `UNAVAILABLE UPSTREAM` (nothing to warm —
the LISTING should not offer them, which is the owner's open decision), `REAL MISSES`, and the exit
code is 1 only for a real miss or an unexplained one.

### 17.2 The refresher is alive; its log is not on disk

Wrong first reading, recorded because it was wrong: `backend/logs/background.log` shows
`vod warm refresh: started` at 12:41:42 and then nothing for 5h45m, which reads as a dead leg. It is
not. The serving API's own log goes to the launcher's console (the known
"`backend/logs/` is not a current log" defect), and the leg's own state answers:

```
GET /api/preview/warm/refresh
  running=true
  last_pass: plan=312 ms=28093 pass_complete=true
             youtube={already:82, queued:5, no_progressive:8, dead:9, failed:0}
             resolve_calls=20 resolve_refreshed=18 fresh_skipped=303
  plan={channels:34, planned:313, Twitch:215, Kick:98, deduped:16, expired:236}
```

`py-spy dump` on the API (pid 63688) shows `vod-warm-refresher` idle at `warm_refresher.py:1830`,
i.e. inside its 300 s wait — a healthy loop.

### 17.3 THE DEFECT: the leg plans the SAVED listing, the contract measures the LIVE one

`plan_youtube_rows` walks `saved_channels[*].vodVideos`, ranking by the `_list_order` the lister
wrote the last time that channel's list was refreshed. The contract (and the grid, and the click)
read `/api/channel/videos`, which fetches the platform's current order. Measured side by side:

| channel | saved-list `updatedAt` | overlap of the plan with the live newest 8 |
|---|---|---|
| `seeelbr` | **2026-11-08T06:13Z (2 days)** | **3 of 8** |
| `gaveta` | 2026-11-10T19:13Z (2 h) | **3 of 8** |

`seeelbr` plan (by `_list_order`): IMJNe9n8_5Y, ZYuSNsj7gPw, 665sFtmQ_DI, GrRGS8d_gPU, ... ·
live newest 8: IMJNe9n8_5Y, GrRGS8d_gPU, A2A6Kk5hrR0, **r4D-44dd498**, **yKn-iHEpw6Q**,
**PAfEoK0fMiE**, **M6N9mmNB1S4**, **gXN_4mZ3LEM**. The five bold rows — the ones a viewer sees and
clicks — are never planned, so they are never warmed, and they are exactly 5 of the 7 REAL MISSES
above. `gaveta` loses `FN8OKT8yglY` the same way (the 6th).

The list refresh that would fix the order is bounded to `YOUTUBE_LIST_REFRESH_MAX_PER_PASS = 4`
because a forced pass over 45 channels burned the shared YouTube budget (20 of 103 fetches refused,
plan overlap FELL 38 → 12 of 103). So the bound is right and the plan's SOURCE is what is wrong:
a 2-day-old saved list cannot answer "what will be clicked next".

Receipt for the fix: this section. The plan is pure, so the acceptance is the same pure call —
overlap with the live newest 8 per YouTube channel, before (3/8 on two channels measured above) and
after.

## 18. The three ways a YouTube row stays cold, measured instead of guessed

The fleet table (§17) said 7 REAL misses, all YouTube. Two lanes of the same surface
were separated today by instrumenting the leg's own stores, and they need different fixes.

### 18.1 The plan a viewer's row is NOT in (6 of 7) - WarmPlanSource owns it

`plan_youtube_rows(saved_channels)` called in-process against the owner's live
`settings.json` (the same function the leg calls, capped slice, 6.3 s):

    plan rows 96
      VfJedNCmmIU IN PLAN        ZYuSNsj7gPw IN PLAN       GrRGS8d_gPU IN PLAN
      H6M9nmHBIS4 NOT PLANNED    A2A6kK5hrR0 NOT PLANNED   FN8OKT8yglY NOT PLANNED

`YOUTUBE_LEG_MAX_PER_PASS=96` and the list is built from the SAVED listing, so rows the
live list has and the saved copy does not are unreachable - the same defect §17.3 landed.
The current plan block also proves the split at source: `candidates` is
`{"Twitch": 216, "Kick": 98}` with NO YouTube key at all (the plan builder at
`warm_refresher.py:887` only ever counts those two), so YouTube is not even part of the
plan object - it is a second, separate leg.

### 18.2 The row the plan DOES hold and the leg cannot warm (1 of 7) - DASH-only videos

`/api/preview/warm/status?url=...` read for those three planned rows: all
`ready:false, bytes:0, head_mode:unknown, session_available:false`. The leg's own
per-row verdict store (`H:\VOD.RIP-data\kd_preview\prog_head\*.noprog.json`, TTL 6 h)
holds 14 vids, including

    VfJedNCmmIU_360.noprog.json   age 111.6 min
    FN8OKT8yglY_360.noprog.json   age 39.8 min
    FiSLExYsHpo / qIbR9JBFwU4 / wdMArdE7vtA_360 / wdMArdE7vtA_720 ...

`yt-dlp -F https://www.youtube.com/watch?v=VfJedNCmmIU` (rc 0, capped slice) proves the
verdict is a property of the VIDEO and not of the fetch:

    299 mp4 1920x1080 60  4031k https  avc1.64002A  video only
    398 mp4  1280x720 60  2006k https  av01.0.08M.08 video only
    401 mp4 3840x2160 60 17363k https  av01.0.13M.08 video only
    (every video format is `video only`; the audio is a separate stream)

So there is no muxed progressive tier at ANY height: the progressive head warm
(`prog_head`) cannot warm this row, and retrying it forever is exactly the loop
`note_no_progressive_tier` was written to stop. The row is not a miss of the leg's
effort; it is a class the current warm path does not cover. A second path would have to
pull N seconds of the video-only stream plus N of audio and mux them locally (the
transcribe path already does that with ffmpeg) - a real implementation, not a timeout.

### 18.3 The gate must stop calling 18.2 a plain miss

The gate reads `ready:false` and prints the row RED with no reason. A row with a
`*.noprog.json` verdict and a `video only` format list is a DIFFERENT verdict from a row
that was planned and never warmed, and the receipt has to be able to tell them apart
before #16 can close: `dash_only` (with the format proof) is a contract decision, while
`planned-not-warmed` is a defect. Same rule as §17: a reason for every miss.

#### What each half costs, so the sizes are known
- 18.1: 6 of 7 measured misses, one leg (`plan_youtube_rows`), acceptance = the two
  channels' overlap goes from 3/8 to 8/8 with no raise of the 4-per-pass list bound.
- 18.2: 14 vids in the last 6 h of the owner's own channels; needs a DASH head-mux path
  and its own budget, and until then those rows must read `dash_only`, not `cold`.

### 18.4 The class was invisible on the route's own default path - fixed

`/api/preview/warm/status` forwards its `prefer_height`, whose default is **0**, into
`prog_head.head_mode(url, height)`, whose default is **360**. The verdict store is keyed
by height, so the route asked for `VfJedNCmmIU_0.noprog.json`, found nothing and answered
`head_mode: "unknown"` for a row whose `_360` verdict was 111 minutes old. Measured pair
on the owner's own store:

    no_progressive_tier("VfJedNCmmIU", 0)   -> False     (what the route asked for)
    head_mode(url, 0)                       -> no_progressive   (after the fix)
    head_mode(url)                          -> no_progressive
    head_mode(url, 720)                     -> unknown         (control: no verdict there)

Fixed in `prog_head.head_mode` (`height = int(height or 0) or 360`), one line, with the
arm `test_the_route_default_height_zero_reads_the_360_verdict` pinning both spellings and
the 720 control. `backend/tests/test_prog_head_no_progressive.py`: **3 passed** (capped
slice, exit 0). DARK in the serving API until the next dev-all spawn.

### 18.5 The gate no longer prices the leg for 18.2

`scripts/measure-warm-coverage.py` printed `real miss: head_mode=no_progressive but not
warm` for that class and counted it in the `warmable` denominator. Now:

- the row carries `why: no muxed tier at any height: yt-dlp -F lists only 'video only'
  formats (head_mode=no_progressive), so no progressive head can exist`;
- it leaves the denominator, and the table prints
  `unwarmable by class=N (head_mode=no_progressive ...)`;
- `real_misses()` keeps excluding it, so the gate's exit code still fails on a real miss
  and an unexplained miss only.

`--self-check` gained the arm that builds exactly that row and asserts the denominator is
`[0, 0]`, that `real_misses` is empty and that the printed reason names the class:
**self-check OK**, exit 0 (capped slice).

## 19. THE PLAN'S INPUT IS NOW THE PAGE THE GRID SERVES (2026-11-10, §18.1's fix)

§18.1 named the defect and this is its fix; the section number continues the
receipt (§18 was already written by the lane that measured the three ways a
YouTube row stays cold). Target: `warm_refresher.py` — `plan_youtube_rows`'s
INPUT, the list refresh that writes it, and the leg's call site in `run_pass`.

### 19.1 The real cause, in one line

**The plan's SOURCE is wrong, not its ranking and not its cap**: it read
`saved_channels[*].vodVideos` — the leg's own truncated snapshot, ranked by
`_list_order` — while the contract, the grid and the click read
`GET /api/channel/videos`, whose page is `archive index ∪ fetch` filtered to the
route's 14-day window (`deps.CHANNEL_DAYS_DEFAULT = 14`) and ranked by DATE.
Two different universes, two different keys.

Evidence, per channel, measured before the fix with
`py -3 tmp/measure-yt-plan.py --only seeelbr,gaveta` (pure
`plan_youtube_rows(settings.saved_channels, max_rows=youtube_leg_row_cap(saved))`
on one side, the live route on the other):

| channel | saved rows | saved-list refresh stamp | max `_list_order` | plan vs live page-1 |
|---|---|---|---|---|
| `seeelbr` | 34 | 236 s (and 2 days for the ROWS) | 13 | **3 / 8** |
| `gaveta` | 261 | 230 s | 261 | **6 / 8** |

and the two mechanisms, measured directly:

1. **`seeelbr`: the platform answers 404 and the attempt is stamped anyway.**
   `_fetch_vod_list("YouTube", "seeelbr", 16)` (the leg's own lister, real
   network) answers:
   ```
   yt-dlp: [youtube:tab] @seeelbr/videos: Unable to download webpage: HTTP Error 404
   yt-dlp: [youtube:tab] @seeelbr/streams: Unable to download webpage: HTTP Error 404
   fetch rows=0        (None: a FAILED fetch)
   ```
   `refresh_channel_lists` stamps `lists["<cid>|YouTube"] = now` for EVERY
   attempt, failure included, so the channel is skipped as FRESH for the whole
   `LIST_REFRESH_AFTER_SEC = 1800 s` — attempt 6 min old, list 2 days old — while
   the route serves 8 rows for it out of the archive index (212 rows).
2. **`gaveta`: the rank is a rank over a window the route does not have.**
   A fresh leg fetch answered 32 rows and ranked them by DATE: `Y7ynYkMYrYw`,
   `KpkSfVkmZ7Y`, `FeaCnAMSQs4`, `Agebrwv_5FE` (10-23), `4GqMGQx8_mk` (10-19),
   `yBLFDXjRtVI` (10-15), `ovmyuJhjsRo` (10-10), `G7n-8q6PuwE` (10-08). The
   route's page for the same channel: the same first three, then the five
   UNDATED rows `019XnNTDFBM`, `QxnRCmfAGY4`, `ZYAHgF_25N8`, `FN8OKT8yglY`,
   `WRnmnvEY6wQ` — because the route's window had already dropped the five dated
   rows older than 14 days. `fetch ∩ live = 3 / 8`.

Control that the decisive step is the route's OWN two functions over the
archive index: `filter_videos_recent_or_all_by_platform(rows, 14)` then
`rank_youtube_rows(rows)` (`services/youtube_service.py`, whose key copies the
route's `_sort_key`) reproduces the route's page-1 exactly — `seeelbr` 8/8,
`gaveta` 8/8 (`py -3 tmp/probe-yt-index-rank.py seeelbr gaveta`).

The rank-major cap was NOT the cause: `youtube_leg_row_cap(saved)` = 120 on this
file and the plan held 104 rows, so nothing was dropped for want of a slot.

### 19.2 What landed (smallest correct shape, and the split is the point)

| file | change |
|---|---|
| `warm_refresher.py` `youtube_plan_input(index_rows, saved_rows, *, days, limit)` | **PURE.** Union by url of the archive index (normalized to the `vodVideos` shape) and the rows already saved — a dated row wins, because a date is what the rank needs — then the route's own `filter_videos_recent_or_all_by_platform` + `rank_youtube_rows`, `_list_order` stamped 1..N, top `LIST_REFRESH_FETCH_LIMIT` (16 = the page plus headroom). |
| `warm_refresher.py` `refresh_youtube_plan_inputs(...)` | **I/O, no network.** Rewrites each YouTube channel's `vodVideos` block from the index for EVERY saved channel, every pass; one settings write, guarded by the existing `_list_signature` (idempotent: three consecutive runs wrote nothing). `only` the YouTube block changes; Twitch/Kick rows are byte-identical. |
| `warm_refresher.py` `run_pass` | calls it right after `refresh_channel_lists` (so the rows that fetch just wrote are in the union) and reports `youtube_input` + the NAMED `list_refresh.deferred`. |
| `warm_refresher.py` `refresh_channel_lists` | the YouTube ceiling is now spent **oldest-first** (the sort moved above the grooming), and every platform it defers is NAMED in `summary["deferred"]`. |
| `backend/tests/test_warm_plan_input_law.py` (new) | 4 mirror arms, offline: the three injected seams are `index_rows`, `fetch`, `persist`. |
| `bend_core/LAWS.bend` family 11 + `PROOF.bend` + `NEGATIVE_INPUT.bend` | 3 laws, 3 proofs, 1 control; `tools/bend_verify.sh` pins them. |

Why this shape and not "raise the refresh bound": **the bound is right and was
not touched** (`YOUTUBE_LIST_REFRESH_MAX_PER_PASS = 4`). The index read is LOCAL,
so the repair costs 0 platform extracts and covers all 15 YouTube channels per
pass; the 4-extract ceiling keeps governing the only thing that spends the shared
limiter — the network fetch. A channel the ceiling defers keeps its OLD stamp (a
deferral is not an attempt), so the oldest-first sort takes it first next tick,
and `summary["deferred"]` names it instead of counting it.

Deleted rather than kept: `none` — the pre-fix path was `plan_youtube_rows` reading
`vodVideos` as-is, and that is exactly what now receives the repaired block. No
flag, no fallback, no second ranking implementation.

### 19.3 Plan vs the live page-1, after

Same instrument, same two named channels (`py -3 tmp/measure-yt-plan.py --only
seeelbr,gaveta`):

```
cap=120 channels=2 plan_rows=103
channel          live saved8 plan8      age  orders missing
gaveta              8      8     8      150    16.0
seeelbr             8      8     8      144    16.0
TOTAL plan-vs-live overlap 16/16
```

Full population, all 15 YouTube saved channels (`py -3 tmp/measure-yt-plan.py`):

```
TOTAL plan-vs-live overlap 94/103
  8/8 x12   (seeelbr, gaveta, titiltei, lubumr, caedrel, srdoglol, nicklink,
             whindersson, jynxzi, surtepi 3/3, adolfz 3/3, astrallixs 1/1)
  7/8  NecrosOW     5/8  Mandiocaa     3/8  JBSniperPRIME
```

The three residuals are NOT rows the plan cannot see: every id the route served
for them is in the index (`bsXgO5hQpzM` etc. under `jbsniperprime`,
`hpyzcgb5N8g` under `mandiocaa`, `cDZ3gf5ekx4` under `necrosow`). They are the
channels whose route PAGE came from a fresh FETCH whose rows are undated: the
route orders those by the tab's own position, and the archive index has **no
order column**, so no index-only reader can reproduce that tie order. Measured
consequence: `NecrosOW`'s plan is *newer* than the cached page the route served
(it holds `FiSLExYsHpo`, 2026-11-10T21:07, which the page does not), and the two
undated tie-broken pages (`Mandiocaa`, `JBSniperPRIME`) lose 3 and 5 slots to
other undated index rows. Before the fix those three channels read **0/8**. The
next step, if the owner wants the last 9 rows: persist the fetch's tab position
into the index (a column), which is a schema change and its own item.

### 19.4 The pass still fits its budget (one real pass)

`py -3 tmp/run-one-pass.py` — `run_pass()` with production defaults, caged at
20 % CPU (`PYTHONPATH=I:/!watcher py -3 -m watcher run --cpu 20 --single
one-real-pass -- py -3 tmp/run-one-pass.py`):

```
plan 314   pass_complete true   budget_stopped 0   cursor 314   ms 53046
list_refresh {channels 19, fetch_calls 37, wrote_channels 7, failed 6,
              skipped_bound 0, deferred [], persisted true}
youtube_input {channels 15, written 9, unchanged 6, rows 116, persisted true}
youtube      {planned 103, examined 103, already 68, no_progressive 10,
              queued 25, deferred 0}
wall=53.0s budget_s=420.0
```

`ms = 53 046` against `PASS_BUDGET_SEC = 420 000`: **53.0 s < 420 s**. The
YouTube list fetches it spent stay inside the 4-channel ceiling (19 channels
refreshed, 37 platform calls, of which at most 4 were YouTube; nothing was
deferred this pass). The repair added one local index read (~2 s warm) and one
settings write to a pass that already spent 119 s on lists.

The SERVING API (dev-all reloaded it at the first edit) carries the same change —
its own `last_pass`, read from `GET /api/preview/warm/refresh`, is
`ms 71531`, `pass_complete true`, `youtube_input {channels 15, written 3,
unchanged 12, rows 48}`, `list_refresh {channels 0, fetch_calls 0}`, so the repair
is **LIVE in the process the owner clicks**, not dark.

### 19.5 Laws, proofs, control, mirror

Three laws in `LAWS.bend` family 11 (model: which rows the plan's input holds,
and whether a channel is pending), discharged in `PROOF.bend`, falsified by
`bend_core/NEGATIVE_INPUT.bend`:

- `the_page_window_keeps_a_dated_row_exactly_inside_it` — `window_keeps` IS
  `not dated OR in_window`. Rejects the window that hides an undated row (a whole
  `seeelbr` page) and its mirror (the dated 40-90 day rows that held `gaveta`'s
  slots).
- `the_plan_input_holds_a_row_exactly_when_a_source_holds_it_and_the_window_keeps_it`
  — the union law; rejects the measured defect (a plan that reads one source).
  The control fails on it at `in_index = True, in_saved = False`.
- `a_channel_is_pending_until_its_attempt_is_fresh` — a deferral is not an
  attempt, so a deferred channel is still pending and first next pass.

```
bash tools/bend_verify.sh
ALL PROOFS CHECK
PASS: negative control NEGATIVE_INPUT.bend fails on the_plan_input_holds_a_row_exactly_when_a_source_holds_it_and_the_window_keeps_it, as it must.
PASS: law inventory matches the pinned 36 laws.
PASS: LAWS.bend alone reports its laws as open claims: Error: 36 TODOs found.
PASS: every pinned law is named by a mirror test (48 files scanned).
PASS: tamper probe A is detected (proof state is checked, not assumed).
PASS: tamper probe B is detected (proof state is checked, not assumed).
== gate green ==   (exit 0)
```

The gate went RED twice on the way (`bend --verdict PROOF.bend` -> `Error: 3
TODOs found`, gate exit 2) for a reason worth naming, because it is the exact
failure the gate's own tamper probes exist to catch: **the three proofs of this
family were erased from `PROOF.bend` while a concurrent lane was writing the
file** (bend printed `SOME PROOFS FAIL` with no `Location:`, which is what an
UNPROVEN LAW looks like — not what a wrong proof looks like). The laws stayed in
`LAWS.bend`, so `grep -c '^law '` said 36 while `def Laws.` said 33: the arithmetic
`laws == defs` is the one-line detector for it, and it is now written down here
instead of being rediscovered. Re-appended, and `36 == 36`.

Mirror watched RED before the fix, then green:

```
py -3 -m pytest backend/tests/test_warm_list_refresh.py -q -k "the_plan_input_is_the_page or a_row_the_index_holds or an_index_row_with_a_date or a_channel_the_budget_deferred"
  RED:  3 failed, 1 passed  (AttributeError: no attribute 'refresh_youtube_plan_inputs' / 'youtube_plan_input')
py -3 -m pytest backend/tests/test_warm_plan_input_law.py -q
  GREEN: 4 passed
py -3 -m pytest backend/tests/test_warm_list_refresh.py -q
  GREEN: 25 passed
```

### 19.6 sha256 of every file touched

```
d043ad36cdc680e78ad6ff7907cf15bad57bb5da53b24f1f9bd3ff011d3abe45  backend/services/preview/warm_refresher.py
0a74c930473d2579de9f278e306468f9378a4c3e7a3cb8ee70868b573d5cc022  backend/tests/test_warm_plan_input_law.py
871747b033a0c83e8fdf10e343d564f1812fc70d2df7879a72dfd27b4a1e7788  bend_core/LAWS.bend
9953f17a6712e9dcfc710c897d3a5d1d53d0d4d5cfbe82fdf798c1ab1a5554e2  bend_core/PROOF.bend
3a7dbc140d9f8052cb63f8a4e827476edddaa984da0f5c53e0e8ba701e40f665  bend_core/NEGATIVE_INPUT.bend
e26d4baecf42d9795e068c193b7cfe1a29aba7789b4ca705a462e20116c63110  tools/bend_verify.sh
```

`bend_core/` was being written by a concurrent lane while this landed (`LAWS.bend`'s hash moved with a line-ending rewrite while `git diff` stayed
clean); the hashes above are the files as this receipt was committed.
`warm_refresher.py`'s hash is of the working-tree file, which ALSO carries the
pre-existing uncommitted `_fetch_vod_list` hunk of §15.3 (not mine); this
commit stages only the hunks of 19.2.

### 19.7 Why the POST arm of 19.4 is named with a subprocess instead of the serving process

`POST /api/preview/warm/refresh` answers `{"running": true, "queued": true}` and
`GET /api/preview/warm/refresh` was read back for 12 minutes without a
`last_pass`: the serving API was being RELOADED by peers' edits every 20-60 s, and
each reload aborts the pass in flight (`tmp/vodrip-devall-supervisor.log`):

```
22:11:06 backend changed: backend\services\archive_db.py           — reloading API
22:11:42 backend changed: backend\services\preview\warm_refresher.py — reloading API   (this lane's `loaded` flag)
22:12:09 backend changed: backend\services\youtube_innertube.py     — reloading API
22:12:47 backend changed: backend\services\preview\prog_head.py      — reloading API
```

An earlier read of the SAME serving process DID complete a pass with the change
loaded — `ms 71 531`, `pass_complete true`, `youtube_input {channels 15,
written 3, unchanged 12, rows 48}` — which is the field presence this section is
about. For an uncontended, end-to-end number the pass was therefore run in a
subprocess with production defaults (`tmp/run-one-pass.py`, caged at 20 % CPU):
`ms 53 046` of `420 000`, reported in 19.4. The pass is the production `run_pass`;
only the process differs, because the serving one is being reloaded by other lanes.

Contract side of the same surface, read after the last reload
(`GET /api/preview/warm/status?url=<row>` over the 8 live newest rows): `seeelbr`
4/8 ready, `gaveta` 7/8 ready with `seconds >= 6.0` on every ready row — the plan
now CONTAINS the rows (8/8 on both, 19.3); the warm fill is the queue's work and
was still in flight at that read, which is why this section claims membership and
not readiness.
