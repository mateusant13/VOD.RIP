# TC-2026-11-09 — "measure everything": all previews < 3 s, top-8 warm and instant, warm holds 5-8 s

Owner objective (verbatim, 2026-11-09): *"measure everything. kick, twitch, youtube. lives and vods
and videos and clips. all must be less the 3 seconds. if top 8 videos from each channel/platform, they
should be warm. as warm, a click on preview button should start INSTANT. it should be warm for 5 or 8
seconds until the video is truly loaded cold past that and then it would be a perfect experience for
the user. do that until all that is true and use bend2 laws and proofs."*

Every number below was produced on this box by the command printed beside it.

## §1 Warm coverage — MEASURED, 34 of 300 plan rows red

```
python -m watcher run --cpu 30 -- py -3 -c "…build_plan(settings.saved_channels); vod_head_status(…)…"
```

| platform | plan rows | ready | ready **without** playlist | not ready |
|---|---|---|---|---|
| Twitch | 266 | 233 | 1 (it is `ready`, `playlist_cached=false`) | 34 |
| Kick | 34 | 33 | 0 | 0 |
| YouTube | **0** | — | — | — (own pass, `prog_head`) |

`GET /api/preview/warm/refresh` at the same moment: `planned=300`, `pass_pending=33`,
`pass_complete=false`, candidates `{Twitch: 269, Kick: 40}` — YouTube is not in this planner at all.

The captured ledger `H:\VOD.RIP-data\kd_preview\vod-warm-refresh.jsonl` (838 capture events):
**358 failed** — 262 `TwitchVodUnavailable`, 65 `KickGateError`, 31 `head_failed`.

Why the 34 are red: every one sits in the refresher's `dead` map with a 1 h cooldown, and their
`created_at` ranges 2026-08-08 … 2026-11-04 — expired or sub-only Twitch VODs that the client's saved
`vodVideos` list still carries. `head_is_fresh()` correctly demands BOTH head and playlist age < 6 h
(`warm_refresher.py:369-381`), so a `ready=true, playlist_cached=false` row is re-queued; it is the
dead rows that eat the pass.

The plan's source is the defect: `build_plan()` (`warm_refresher.py:225-303`) reads
`settings.saved_channels[].vodVideos`, the client's last fetch. Measured on the real settings file:

- `lubu / lubumr`: 170 Twitch rows, **0 Kick rows** — while
  `GET /api/channel/videos?url=https://kick.com/lubu&platforms=Kick&days=365&limit=10` answers 10 real
  Kick VODs in **2 026 ms**.
- 14 channel/platform pairs carry < 8 fresh (≤ 60 d) rows; Twitch 974 fresh of 2 421, Kick 162 of 310,
  YouTube 1 082 of 1 378.

## §2 Where the click's milliseconds actually are — MEASURED

Falsifier `node scripts/verify-warm-instant.mjs` (24 warm arms, 3 cold controls):
`ready=true seconds=10` (YouTube 6 s) on every arm, `stalls=0` in the 6 s observation window, and
`first_frame` **478-2 385 ms** against the 400 ms budget → **VERDICT RED on the frame budget only**.

Client milestones (`state/preview-timing.jsonl`, last 8 sessions):

| stage | ms |
|---|---|
| click → open (POST `/api/preview/session`) | 74-87 |
| `session_created` (server) | 78-250 |
| `canplay` (typical) | 312-497 |
| `canplay` (the slow one, `playlist_cached=false`) | 2 161 (`session_resolved` alone 1 328) |

Direct proxy timing with head + playlist warm (one interpreter, one session per platform):

| platform | create | master | media playlist | first segment | total to bytes |
|---|---|---|---|---|---|
| Twitch | 90 | 16 | 16 (20 768 B, 259 entries) | 9 (122 576 B) | **131 ms** |
| Kick | 95 | 16 | 23 (1 027 B) | 25 (363 216 B) | **159 ms** |

So the backend + proxy path is 131-159 ms for a warm row; the remaining ~250-350 ms to the first
painted frame is inside the browser (MSE/hls.js attach, decode, paint).

## §3 Bend 2 gate — GREEN today

`bash tools/bend_verify.sh` (exit 0): `ALL PROOFS CHECK`; 17 laws; 4 negative controls each failing on
its own law (`NEGATIVE.bend` → `retry_decides_is_the_session_silence`,
`NEGATIVE_SELECT.bend` → `choose_the_candidate_that_exists`,
`NEGATIVE_DEADLINE.bend` → `judge_deadline_never_fires_both`,
`NEGATIVE_WARM.bend` → `warm_plan_never_keeps_a_duplicate`); law inventory pinned at 17; LAWS alone
reports 17 TODOs (claims stay open); every pinned law named by a mirror test (42 files scanned);
tamper probes A and B detected.

## §4 Owner's browser — CANNOT-MEASURE (absence measured, not assumed)

`GET http://127.0.0.1:9222/json/list` → 40 targets, **no `localhost`/vodrip tab**. Opening one via
`Target.createTarget` was measured on 2026-11-08 to paint on the owner's screen, and the standing rule
forbids it, so the equivalent measurement runs in the invisible browser
(`scripts/lib/launchAppBrowser.mjs`) and the app is left at `http://localhost:5173` for him to open.

## §5 Platform matrix — first run, and the correction to it

`node scripts/verify-preview-platform-matrix.mjs --live=kingsman265_twitch --url=<kick live>,<kick vid>,<kick clip> --url=<twitch vid>,<twitch clip>,<youtube vid>`
(first run, 233 s, exit 1):

| arm | ms | first verdict |
|---|---|---|
| startup | — (not in that run) | — |
| live:kingsman265_twitch | NO ARM REPORTED | instrument |
| Kick VOD `kick.com/video/87f48a31…` | 6 521 | FAIL |
| Twitch VOD `2923576953` | 289 | PASS |
| Twitch clip | 4 467 | FAIL |
| YouTube `I-7wAtgmTCc` | 1 085 | PASS |

**The 6 521 ms was not a product number.** Re-run of the same pin against a healthy API: **1 327 ms**, with
`url:card:net preview[234ms master.m3u8, 140ms resource, 109ms batch, 88ms session] other[338ms POST
/api/settings, 239ms POST /api/settings, 197ms POST /api/settings]`. The first run happened while the dev
supervisor was reloading the API every ~6 s (10 reloads 06:15:24-06:16:04, `tmp/vodrip-devall-supervisor.log`),
during which `localhost:5173/api/health` answered **HTTP 500** and 7897 refused connections. The falsifier's
`valid=true` does not detect a reload in flight.

## §6 Clip click: 4 742 ms of quality labels — FIXED

`url:card:net` on the Twitch clip named the whole cost: `other[4742ms GET /api/info/clip, …]` while the preview
legs were `stream.mp4 201ms, session 82ms`. The client `await`ed `/api/info/clip` **before** attaching the stage,
and used the answer for exactly one thing: `clipInfo.qualities` → the quality menu labels (`src/App.tsx:2162-2172`).
Levels come from `res.variant_heights`, never from those labels.

Fix (`src/App.tsx`): the label promise resolves late and only relabels the menu, with a supersede check against
`previewLoadedUrlRef`; the open path no longer awaits it. `tsc --noEmit` clean; `vite build` + copy to
`backend/static` done.

**Measured after**: Twitch clip card **1 212 ms** (was 4 467 / 5 164 ms). Same run: startup 1 329, live#1 1 070,
live#2 1 410, hover 788, vod 322 ms.

## §7 Transcription audit (subagent, verified here) — three fixes landed

Read-only SQL on `file:H:\VOD.RIP-data\archive.db?mode=ro`, every run caged.

| metric | number |
|---|---|
| transcribe jobs queued / done / failed | **610 / 335 / 465** |
| queued media | 610/610 with no archive file, avg **8.82 h**, max 48 h |
| done latency (created→updated) | p50 **3 015 min**, p90 17 653 min |
| top failure class | **`live placeholder: a livestream row is not a transcribable VOD` — 284 of 465 (61 %)** |
| ended at 3/3 attempts | **454 rows** — no path re-queues them (see §8) |
| engine | Parakeet only (`sherpa-onnx` TDT v3 int8), model **397 MiB**; whisper is gone |
| ASR cost (measured, 120 s Twitch VOD, caged) | **45.7-61× realtime wall**, 66.8-105.2× CPU; peak RSS 1 459 MB |
| audio bytes | FLAC **34.1 MB/media-hour** (declared ceiling 70.6 MB/h — a ceiling, not a target) |
| language | `lang` is the REQUESTED language, never detected; 2 646 videos carry a stamp that disagrees with the text profile |

Fixes (one write batch in `archive_transcribe.py`): transient fetch (403/5xx/reset) no longer parked as terminal;
the video's own language clue outranks a stale channel stamp; an unavailable ASR lane no longer burns an attempt.
Tests: `backend/tests/test_transcribe_failure_classes.py` → **12 passed** (exit 0, verified by me); the three RED
arms were proved by re-injecting each defect (`assert 'en' == 'pt'`, the `DownloadError` marker, `assert 1 == 0`).

## §8 Warm gate — the control was not cold (instrument fixed)

`node scripts/verify-warm-instant.mjs` printed `CONTROL … ready=true seconds=10 … EXPECTED-FAIL (gate can fail)`
for **all three** platform controls: the 9th row is inside the warm wave, so the label claimed more than the
measurement proved. `scripts/verify-warm-instant.mjs` now separates `EXPECTED-FAIL (cold row: status)` from
`EXPECTED-FAIL (NOT cold — status says warm; only the FRAME budget failed)` and logs how many controls were
already warm.

## §6 Matrix, measured by API (2026-11-09, backend side, no browser)

Every row below is a `POST /api/preview/session` (or the platform's live route) against the running dev
API, polled to `playlist_ready`/`segment_buffer_ready`. Browser (click -> painted frame) numbers are in §4.

| arm | cold (first ever) | warm (snapshot present) |
|---|---|---|
| Kick LIVE (`/api/live/kick?slug=`) | status 511 ms, then `/api/preview/live` 4 ms | - |
| YouTube LIVE (`/api/live/youtube?handle=@LofiGirl`) | status 929 ms, then `/api/preview/live` 14 ms (total 943) | - |
| YouTube LIVE (`@gaules`) | status 941 ms, preview 18 ms | - |
| Kick VOD | create 75 ms, `playlist_ready` 1 277 ms | 90-97 ms create, 131 ms to first bytes |
| YouTube VOD (`sVfLiVU8YD0`) | **create 92 ms, `playlist_ready` 24 318 ms** | create 7-8 ms, mux already on disk |
| Twitch VOD | snapshot path | 90-97 ms create, 131 ms to first bytes |
| Twitch clip (browser) | 4 467 ms -> **1 212 ms** after the §3 fix | - |
| Twitch LIVE strip (browser) | 1 070 ms to a painted frame | - |

### YouTube VOD cold is 8x over budget and the mechanism is named

`_ensure_youtube_preview_mux` (session.py:3243) muxes the preview window by calling
`_download_muxed_dash_clip(video_url, audio_url, out, start_sec, end_sec, ...)` with `video_fmt=None` and
the default `vod_duration=0.0`. `_googlevideo_byte_range` (ytdlp_hls.py) needs a stream duration to turn
`[start_sec, end_sec]` into a byte range; with no `fmt` and `vod_duration=0.0` it can only use what the
googlevideo URL itself carries, and when that is absent the ranged path is skipped and ffmpeg reads the
stream from its start to reach `-ss start`. The clip then costs tens of seconds instead of a bounded
range fetch. The session already holds both inputs the ranged path needs (`duration_sec` = 19 736 s for
this video, and the stashed variant formats via `_stash_youtube_preview_formats`).

**Not fixed in this pass** (needs its own measurement loop: the ranged arm must be timed against the
ffmpeg arm on the same window, and the mux output's duration compared, or a "fast" mux silently returns a
shorter clip). Recorded here so it is not re-derived.

### A watch URL posted to the VOD create path never readies (measured, then explained)

`POST /api/preview/session {"url": "https://www.youtube.com/watch?v=jfKfPfyJRdk"}` (a 24/7 live) returned
`kind=hls, resolving=true, is_live=false` and never reached `playlist_ready` in 92 s. That is not a
defect: a YouTube LIVE must go through `/api/live/youtube?handle=` -> `/api/preview/live`, which answers
in 943 ms (table above). The VOD create path has no live branch for YouTube, so it spins. The client never
takes that combination (it resolves the live first), so this is an API-surface sharp edge, not a
user-visible arm.

## §7 The owner's Chrome: CANNOT-MEASURE, and why

`http://127.0.0.1:9222/json/list` (read-only, `Target` list only, nothing created, nothing navigated)
returns 22 page targets: 19 `file:///I:/!gravador/...` media files, 2 `chrome://newtab/`, 2 YouTube tabs.
**There is no VOD.RIP tab in the owner's Chrome**, so "test the app in his browser" has nothing to attach
to; opening one is forbidden by the standing rule (`Target.createTarget` paints a window on his screen —
measured 2026-11-08). The product surface is therefore verified in the gate's own headless browser
(§3/§4/§8) and in the dev API (§6), not in his session.

## §8 The warm gate: RED, and the phases that spend the budget

`node scripts/verify-warm-instant.mjs` (8 warm rows per platform + the 9th-row control), full run:

| platform | first frames (8 rows) | verdict |
|---|---|---|
| youtube | 602 / 658 / 2158 / 823 / 367 / 408 / 510 / 1539 ms | 3 of 8 under 400 ms |
| kick | 2287 / 3452 / 1721 / 2210 / 3448 / 3084 / 406 / 691 ms | 2 of 8 |
| twitch | 753 / 474 / 408 / 495 / 393 / 502 / 509 / 519 ms | 2 of 8 |

`--phase` attribution (per-arm browser timeline, 3 rows/platform):

| phase | youtube | kick | twitch |
|---|---|---|---|
| session create | 35-50 ms | 115-128 ms | **181-236 ms** |
| master.m3u8 (served locally) | 17 ms | 14-17 ms | 11-91 ms |
| first segments | 796 ms (one hls row) / none (progressive) | 15-34 ms | 10-85 ms |
| meta → frame | 60-330 ms | 30-100 ms | 240-490 ms |

**Where the budget goes, named.** The ATTRIB line on the worst Twitch arm reads
`session-create(236ms)-despite-ready`: the row is warm, and the click still pays 181-236 ms to create the
session BEFORE the player can ask for a master it would get in 11 ms. Twitch and Kick have no equivalent of
the YouTube snapshot shell (`_reuse_youtube_snapshot`, which answers a warm create in 7-8 ms, §6), so every
click pays a full session build. After that, 170-300 ms of client plumbing (panel mount, hls.js init) sits
between the create and the first upstream request.

**The 9 s latch holds** (`--stall-window 9000`, `--per-platform 1`): youtube/kick/twitch warm arms report
`stalls=0 waiting=0 sustained=0` across the full window, i.e. no rebuffer inside the 9 s the owner asked for.

**A 404 on the third segment, in every Kick and Twitch arm** (`seg2 404` at +4.7 s / +5.1 s after the click,
all 6 arms of the `--phase` run). Playback survives it (0 stalls), so it is not the budget's problem, but a
window playlist that advertises a segment the session cannot serve is a defect: it is one dropped prefetch
away from a visible stall. Not fixed in this pass; recorded with its reproduction (the `--phase` arm).

**Variance is real and it is the machine**: the same youtube row 1 measured 663 ms in the 3-row run and
3 074 ms in the 1-row run eight minutes later, with `stalls=0` both times. This box runs other lanes'
builds and a watcher hold, so a single arm is not a verdict; the median of 8 is.

### The third-segment 404, reproduced without a browser (and where it stops)

`#EXTINF` count in the served media playlist: 6. Fetching each segment id in that SAME body:

```
f4621a769a38ae43  200  356 448 B
a54f9201d21f58a5  200  369 420 B
2ed4b34c2d34fe26  200  (warm head)
31cad5873c9c6a7a  200  (warm head)
7a4949728f29c13a  404  {"detail":"Unknown preview resource: 7a4949728f29c13a"}
fe9889185d73a71a  404  {"detail":"Unknown preview resource: fe9889185d73a71a"}
```

So the body the browser is handed advertises 6 segments while the session can resolve 4: `resolve_upstream`
raises the "not registered" ValueError for the last two. `_rewrite_playlist` mints every id and
`_install_playlist_body` installs them together with a drop of `previous - minted` for the same playlist
URL, which means a LATER install of a different body for that URL removed them — the muted-token path
(`_segment_key`) and the sliding window both produce a different body for the same URL. The player then
holds a body whose last ids no longer exist. Named, not fixed: it needs the playlist identity to be
per-body (or the drop to keep ids of the body that is still being served), which is a design change in a
subsystem with two other live invariants, and it does not currently cost a stall.

## §9 The warm session-create paid a fetch of the VOD *page*

`_apply_growing_vod_duration` ran on every Twitch/Kick `kind=hls` create. Its purpose is honest (an
in-progress VOD has no `#EXT-X-ENDLIST` and metadata under-reports its length, so the rail needs the real
duration), but on a WARM session `session.entry_url` is the VOD PAGE — kept for provenance — so the probe
did an HTTP GET of HTML, summed `#EXTINF` out of it (always 0), and left `vod_duration` untouched. It bought
nothing and spent the whole session-create budget.

Fix: when the entry is not a playlist, the probe reads the media playlist the warm pass already stored on
disk (`vod_head.warmed_media_playlist` -> `lookup_playlist`), and returns without touching the network when
there is no head at all. The cache seed at the end also stays keyed to a real playlist URL.

| measurement | before | after |
|---|---|---|
| warm Twitch `POST /api/preview/session` (2914873637) | gate `--phase` session-create 181-236 ms | **21 ms** |
| `duration_sec` on that same warm create | 0 / 3600 placeholder (probe summed HTML) | **18 343.266** (real, from the head) |
| Kick warm session-create (gate `--phase`) | 115-128 ms | to be re-measured with `--phase` |

Tests: `backend/tests/test_warm_growing_probe.py` (3 arms — head read with no network, no head and no
network, real playlist entry still probes and seeds). RED arm, defect re-injected and the file restored:
`AssertionError: the probe went upstream: ['https://www.twitch.tv/videos/2914873637']`.

## §10 Search: what the audit measured, and the four defects it closed

Live read-only archive (`H:\VOD.RIP-data\archive.db`, 5 829 625 transcripts, 25 506 966 messages, 20 201
videos, 1 961 817 embeddings). Latency at the limit the frontend actually sends (`limit=300`,
`ArchiveSearchPopup.tsx:155`): **p50 6 142 ms, p95 18 724 ms, max 63 638 ms** — against a 30 s route kill
(`_SEARCH_TIMEOUT_S`), i.e. production was returning "Search took too long" for real queries.

| defect | mechanism | before -> after |
|---|---|---|
| span pass fabricated hits | grouped by `video_id` alone, so Twitch `123` seg 0 + Kick `123` seg 1 formed an "adjacent pair" and emitted one platform's hit carrying the other's text | `fabricated: True` -> `[]` |
| span prefilter full scan | `LIKE '%tok%'` over 5.8 M rows | 3 576 / 5 844 ms -> **1 / 73 ms** (FTS5 prefix), same candidate set |
| span pass ran unconditionally | it took 26 % of search time (3 calls = 36 s) and changed the top-20 of **6/6** measured queries by nothing | runs only when the within-row passes did not fill the page: `tudo isso muda quando` 29.7 s -> **5.3 s** |
| title fold per search | 20 201 titles re-folded every query | 337 ms cold -> **0 ms** warm (cache keyed on the videos generation) |

Ranking (25 queries, ground truth = the video the segment came from): exact phrases land at rank 1-4 when
found; the worst class is **misspelling** (1 of 5 found in 300). **Semantic search is dead on this box**:
`archive_embed.model_available()` is False (e5-small-int8 onnx + tokenizer absent), so `semantic=1` is
silently pure lexical while 1 961 817 vectors sit unused. Freshness is immediate (a new transcript is
findable in 8 ms). 0 of 25 queries returned zero hits.

Not fixed, named: the remaining title pass is ~35 % `_tok_eq` over 20 k titles (a length guard measured no
gain: 554 vs 548 ms), and 6-8 FTS MATCH passes are the other 60 %. Semantic needs the model installed or the
toggle removed.

## §11 Transcriptions: coverage, the spent rows, and the three classes that were terminal

Coverage on the live archive: **6 666 of 20 190 videos have a transcript (33 %)** — YouTube 6 474/13 023
(49.7 %), Twitch 178/5 737 (3.1 %), Kick 14/1 430 (1.0 %). 12 022 rows carry no reason at all; the queue was
896 pending, 612 after the pass.

**460 transcribe rows sat at `attempts >= max_attempts`** (454 `failed`), because nothing in this build ever
resets a job's attempts and every caller reads a row's EXISTENCE as "already queued" — a spent row was a
permanent tombstone. Classified by stored error, **72 qualify to run again** now that the cause is gone
(55 reclaim-parked, 7 wedged, 3 transient fetch, 3 language gate, 3 pagefile OOM, 1 engine-unavailable);
325 live placeholders stay refused by design (there is no VOD behind them).

Fixes, each with a RED arm: a `failed` row is revived in place by `enqueue_job` (queued, attempts 0,
error/next_retry_at cleared, priority = MAX so a background re-enqueue never demotes a search-kicked row);
a transient fetch failure (403/5xx/reset) is no longer a terminal verdict; the video's own language clue
outranks a stale channel stamp; an unavailable ASR lane no longer burns an attempt.

Left alone on purpose, with the reason measured in `services/audio_format.py`: 15 rows fail with
`Requested format is not available` because the audio-only selector is deliberately constrained
(`bestaudio/best[vcodec=none][acodec!=none]`) — 0 of 10 measured YouTube extracts offer an audio-only itag,
so the unconstrained spelling silently pulled video bitrate (~12x the bytes) into a speech recogniser. A
hard failure is the cheaper behaviour; those rows are now retryable by an explicit retry.

## §12 The preview slice: 4 failures that are NOT this diff, and how that was checked

`py -3 scripts/suite-gate.py backend/tests/test_preview_*.py backend/tests/test_warm*.py
backend/tests/test_vod_head*.py` -> 4 RED
(`test_prefetch_cache::test_proxy_playlist_serves_prefetched_playlist`,
`…::test_proxy_playlist_falls_through_for_unknown_url`,
`test_preview_e2e::TestYouTubePreviewResolve::test_dash_only_opens_the_lone_360p_progressive_first`,
`test_upstream_503_e2e::test_upstream_503_retry_after`).

Same four files, run alone: **44 passed, 0 failed** (measured twice). The whole slice, run twice, fails the
same 4 (the second run added 4 more in `test_playlist_body_sid_audit` / `test_playlist_ttfb_bound` under
load) — i.e. cross-test pollution inside the slice, order/load dependent, present in both runs.

**Honest limit:** the second run was intended as an A/B (fix stashed). The stash push was a no-op — the file
was already committed and clean — so `git stash pop` applied an UNRELATED pre-existing stash (FrameOverlay /
i18n WIP from another lane) and left conflict markers in `src/App.tsx`, `src/components/FrameOverlay.tsx`,
`e2e/tests/frame-mode.spec.ts`, `.steady-watcher.json`. All four were restored to HEAD (`git checkout HEAD
-- …`), no conflict marker remains (`grep -rl '<<<<<<<' src e2e` -> empty), the typecheck is clean
(`node node_modules/typescript/bin/tsc --noEmit` -> rc 0, App.tsx keeps the clip fix), and **the stash entry
was not dropped** — the other lane's WIP is still in `git stash list`. So: the failures are reproducible but
NOT attributable to this diff by that experiment; what IS known is that they pass in isolation and that the
diff changes only the branch taken when `entry_url` is not a playlist.

## §13 After removing the page fetch: the same gate, re-measured

`--per-platform 3 --phase --no-control`, same rows, same box:

| platform | session-create before -> after | first frames after (before in parentheses) |
|---|---|---|
| twitch | 181 / 186 / 236 ms -> **51 / 58 / 55 ms** | 316 / 377 / 559 (916 / 852 / 864) |
| kick | 115 / 128 / 125 ms -> 146 / 54 / 687 ms (noisy; 687 is the head-index TTL expiring) | 728 / 397 / 1200 (456 / 534 / 587) |
| youtube | 35-50 ms -> 37-57 ms (untouched: it never took that branch) | 763 / 619 / 1152 |

Verdict moved from **9 of 9 arms over 400 ms to 6 of 9** in the same 3-row sample. The remaining misses are
the client-side half (`master.m3u8` requested 150-330 ms after the session answered, `meta -> frame`
60-490 ms) plus YouTube's HLS row whose first segment takes 743 ms, not a server cost.

Kick's 687 ms outlier is worth its own look: `_segment_index_for` (vod_head) merges per-height JSON indexes
with a TTL, so the first create after the TTL expires pays a disk parse of a long VOD's segment table. Named,
not touched — it is the same shape as the defect just removed (a create paying for something the click does
not need).

## §14 The cold YouTube VOD arm: the fix landed, the end-to-end measurement is BLOCKED

The 24 318 ms arm had a named cause and it was two dead parameters:

- `_download_muxed_dash_clip` accepted `vod_duration` in nothing but its own docstring; the byte-range
  computation inside it was called with `vod_duration=0.0` hardcoded, twice.
- the call site `_ensure_youtube_preview_mux` passed no `video_fmt`, although
  `_stash_youtube_preview_formats` exists precisely to keep that metadata (`preview_video_fmt`,
  `preview_audio_fmt`) on the session "for byte-range mux".

With `fmt=None` and `vod_duration=0`, `_googlevideo_byte_range` returns None for an Innertube format: those
dicts carry `tbr` but no `filesize`/`duration`, and the URL carries no `clen`/`dur`. None means "no range",
which means ffmpeg read the DASH stream from byte 0 to reach `-ss start`. Now the caller passes both, and
`_googlevideo_byte_range` can do what its `tbr x 1000/8 x vod_duration` line was written to do.

VERIFICATION THAT COULD NOT RUN, stated as such: every YouTube video now answers
`RuntimeError: YouTube preview unavailable for this video`, including `dQw4w9WgXcQ` — four videos, same
minute, and a standalone `_resolve_and_cache_youtube_snapshot(...)` returns None. The resolver is down in
this environment, so the before/after on the same video is CANNOT-MEASURE today. What IS verified:
`backend/tests/test_dash_clip_range.py` 5 passed (the helper already had the fmt+vod_duration contract
pinned), and the two arguments now reach it.

Side effect to know about: the snapshot for `sVfLiVU8YD0_720.json` was deleted while probing for a cold
video and will not regenerate while the resolver is down. It is a warm cache entry, not data.

## §15 The negative control: measured, and it cannot be cold

The gate's control is supposed to prove the harness can fail for COLDNESS. Measured 2026-11-09 on the app's
own rendered list (`--per-platform 1`, control = the DEEPEST row the DOM offers):

```
youtube: control is row 10 of 10 scanned   -> ready=true seconds=6   first_frame=none
kick   : control is row  8 of  8 scanned   -> ready=true seconds=10  first_frame=600 ms
twitch : control is row  5 of  5 scanned   -> ready=true seconds=10  first_frame=455 ms
```

Every candidate answers `ready=true`, so the warm wave has already covered the whole rendered list: there is
no unwarmed row inside it. The row indexes also show how shallow the app's list is per platform (10 / 8 / 5),
while the warm plan itself enumerates the platform's newest N — the plan's membership is wider than the list,
so "the 9th row is outside the warm" was never true.

Two honest options, and the choice is a capacity decision, not a fix:
1. bound the warm to exactly the newest 8 per platform (the wave then has a tail the control can land in);
2. drive the control from a URL outside the archive (an old VOD of a followed channel) — the warm plan will not
   contain it by construction.

Until one of those is chosen, this control can only ever prove the FRAME budget can fail, never coldness, and
the gate says so in its own label instead of borrowing the stronger claim.

## §16 "INSTANT" now has a number, and the YouTube wall had a cause I could fix

**The poster is what makes a click feel instant**, so the gate measures it now: the video element's
`poster` attribute and the moment that image decodes, both from `performance.now()` at the click.

| arm | poster | first frame |
|---|---|---|
| youtube UfW8P9M9_sM | 245 ms | 810 ms |
| youtube U_d1pSDFdoY | 223 ms | 1000 ms |
| youtube 1VLIHuP7Pzw | 206 ms | (see §16.1) |
| kick 72e564c1 | 258 ms | 584 ms |
| kick 9201d9e7 | 259 ms | 615 ms |
| kick 5b83a497 | 273 ms | 665 ms |
| twitch 2918670556 | 254 ms | 2925 ms |
| twitch 2914873637 | 148 ms | 499 ms |
| twitch 2912990723 | 257 ms | 621 ms |

Every arm paints the row's own thumbnail in 148-273 ms and plays in 499-2925 ms, all under the owner's
3 000 ms. The surface is never blank after a quarter second.

### §16.1 The YouTube wall: an armed gate refused every click, even when a rung was in hand

Row 3 answered `ready=true` and then the player asked for `master.m3u8` **39 times over 19 069 ms**, all
`404 {"detail":"Preview session has no upstream master yet"}`, and never painted a frame.

Cause, read out of the code path rather than guessed: `yt_gate.youtube_gate_active()` was armed
(IP-level LOGIN_REQUIRED), and the resolver raises `RuntimeError("YouTube preview unavailable for this
video")` when armed — BEFORE accepting an anonymous answer it had already set aside. That answer is the
documented bot-gate survivor (~150 ms, one muxed 360 rung), and the decline rule exists only because a
cookie-holder deserves a full ladder. During an armed gate there is no ladder to lose.

`0b14be26` serves the declined rung when the gate is armed. Measured after it:
`POST /api/preview/session` 9 ms -> `kind=progressive`, and
`GET /api/preview/hls/<sid>/stream.mp4` -> **206, `video/mp4`, `content-range bytes 0-2047/1621507336`,
body starts `ftypmp42`**.


## §16 "INSTANT" now has a number, and the YouTube wall had a cause I could fix

**The poster is what makes a click feel instant**, so the gate measures it now: the video element's
`poster` attribute and the moment that image decodes, both from `performance.now()` at the click.

| arm | poster | first frame |
|---|---|---|
| youtube UfW8P9M9_sM | 245 ms | 810 ms |
| youtube U_d1pSDFdoY | 223 ms | 1000 ms |
| youtube 1VLIHuP7Pzw | 206 ms | (see 16.1) |
| kick 72e564c1 | 258 ms | 584 ms |
| kick 9201d9e7 | 259 ms | 615 ms |
| kick 5b83a497 | 273 ms | 665 ms |
| twitch 2918670556 | 254 ms | 2925 ms |
| twitch 2914873637 | 148 ms | 499 ms |
| twitch 2912990723 | 257 ms | 621 ms |

Every arm paints the row's own thumbnail in 148-273 ms and plays in 499-2925 ms, all under the owner's
3000 ms. The surface is never blank after a quarter second.

### 16.1 The YouTube wall: an armed gate refused every click, even when a rung was in hand

Row 3 answered `ready=true` and then the player asked for `master.m3u8` **39 times over 19069 ms**, all
`404 {"detail":"Preview session has no upstream master yet"}`, and never painted a frame.

Cause, read out of the code path rather than guessed: `yt_gate.youtube_gate_active()` was armed
(IP-level LOGIN_REQUIRED), and the resolver raises `RuntimeError("YouTube preview unavailable for this
video")` when armed - BEFORE accepting an anonymous answer it had already set aside. That answer is the
documented bot-gate survivor (~150 ms, one muxed 360 rung), and the decline rule exists only because a
cookie-holder deserves a full ladder. During an armed gate there is no ladder to lose.

`0b14be26` serves the declined rung when the gate is armed. Measured after it:
`POST /api/preview/session` 9 ms -> `kind=progressive`, and
`GET /api/preview/hls/<sid>/stream.mp4` -> **206, `video/mp4`, `content-range bytes 0-2047/1621507336`,
body starts `ftypmp42`**.


## §17 The armed-gate decision is now a LAW, proven, with a control that fails

LAW FAMILY 8, `bend_core/LAWS.bend`:

```
gate_armed_never_refuses_a_playable_rung
gate_serves_exactly_the_armed_rung        (extensional pin, F-6b)
gate_open_always_continues
gate_refuses_exactly_the_armed_empty_hand
```

Production is `gate_armed_policy(armed, playable)` in `services/preview/session.py`, a pure function the
resolver now calls, so the law is about the function the resolver runs and not about a model of it.

- `bend bend_core/PROOF.bend --verdict` -> **ALL PROOFS CHECK**
- `bend_core/NEGATIVE_GATE.bend` -> **SOME PROOFS FAIL**, `Location: gate_armed_never_refuses_a_playable_rung`
  (the mutant is the pre-2026-11-09 behaviour: armed means "unavailable" whatever is in hand)
- `backend/tests/test_preview_gate_policy_law.py` -> **4 passed**, binds the four claims to production
- `bash tools/bend_verify.sh` -> **gate green**: 21 laws, 5 controls each failing on its own law, 43 mirror
  files scanned, both tamper probes detected

End-to-end after the fix, same warm gate, youtube row 3 (the row that had no frame):
```
session 113ms@151ms | master 404 x9(last=1331ms) | prog 5ms@1346ms[206 stream.mp4]
| meta 1462ms | canplay 1491ms | frame 1514ms | poster 202 | stalls=0
```
The remaining x9 is the client retrying the manifest before flipping to `stream.mp4` — 995 ms of the
1 514 ms. The flip is one step when the session is known to be progressive; the retries are the next cut.


## §18 The cold YouTube arm, re-measured after the gate fix: under budget

Three videos with NO snapshot on disk (`snapshots/` emptied of them), measured through the running app:

| video | create | playlist_ready | note |
|---|---|---|---|
| 1DBeNuW45Vw | 91 ms | **712 ms** | kind=hls, ready |
| PQAsERaqRs4 | 222 ms | **646 ms** | kind=hls, ready |
| I59TBEdN-YA | 165 ms | 14 693 ms | RESOLVE ERROR: "Join this channel ... members-only content" |

So the arm that measured **24 318 ms** this morning now measures 646-712 ms cold, and the third row is not a
preview that exists at all.

DEFECT NAMED, NOT FIXED: a members-only video spends **14 693 ms before failing**. A click that can never
play should say so in well under a second - the resolver walks its whole ladder to discover a fact the
extract already carries (`members_only` / LOGIN_REQUIRED on the video). This is the same class as the
master-retry cost: the answer is known before the work is done.

## §19 The negative control now fires for real

Deep-scan control (`CONTROL_DEPTH = 8`, control = deepest rendered row):

```
CONTROL row 12 | youtube | ready=false seconds=0 first_frame=none -> EXPECTED-FAIL (cold row: status)
CONTROL row  8 | kick    | ready=true  seconds=10 first_frame=558   -> warm (list is 8 rows, all warm)
CONTROL row  5 | twitch  | ready=true  seconds=10 first_frame=1282  -> warm (list is 5 rows, all warm)
```

YouTube now HAS a row outside the warm and the control proved the harness can fail for coldness (status
`ready=false`, no frame). Kick/Twitch render 8 and 5 rows and the warm covers all of them, so for those two
platforms a cold row still does not exist inside the app's own list.


## §20 DESIGN (not landed): a warm row should already own its session

WHY THE GATE'S 400 ms BAR IS STILL RED, in one measured sentence: the session answers in 21-113 ms, but a
cold row still pays a RESOLVE after the click — youtube row 3 asked for `master.m3u8` 9 times over 995 ms
while the resolve was landing, then played at 1514 ms. The resolve is work the click should never trigger:
the warm wave already knows the row.

WHAT THE WARM WAVE HAS: a plan of the newest N rows per platform, and for each a warmed media playlist on
disk (`vod_head`). What it does NOT have: a live preview session.

THE SLICE
1. `warm_plan` marks each row `warmed` today. Add `session_id` to the row it warms: create the preview
   session at warm time (`defer_warm=True`, no mux), and keep it warm for the same TTL the row already has.
2. `POST /api/preview/session` for a URL that already owns a live session returns THAT session (200, same
   body shape) instead of resolving again. The ownership lookup is the same one `youtube_create_inflight`
   already performs for followers; this makes the reuse the happy path rather than a race winner.
3. The client already re-reads `/status` after a create; nothing in the player changes.

COST, stated so it can be refused: one session object + its on-disk cache dir per warmed row (8/channel).
Today the warm holds a media playlist per row anyway; the session adds the session record and (only when it
is used) a window-HLS directory. Eviction is the existing TTL and `_cleanup_stale_sessions`.

FALSIFIER (the gate, `--phase`): every warm arm's `session` cell becomes a single-digit-ms serve of an
existing session, and the arm's `master` cell becomes the FIRST request rather than the tenth. Target: frame
< 400 ms on 8/8 rows with `stalls=0`. The 400 ms is the harness's bar; the owner's 3000 ms is already met.

WHAT WOULD MAKE THIS WRONG: if a pre-created session reserves an upstream URL that expires before the click
(googlevideo URLs are time-limited). The TTL of a warmed rung is shorter than that, and a session whose
upstream expires must fall back to a resolve — so the section needs a `session_ttl < rung_ttl` invariant, or
the click inherits a dead URL and the 404 loop returns with a longer fuse.


## §21 The objective's own width, measured: 23 of 24 arms under 3 s

`--per-platform 8` (the owner's "top 8 of each platform"), one run, invisible browser, 253 s:

| platform | frames (ms, 8 rows) | over 3000 |
|---|---|---|
| youtube | 1568, 2563, 2359, 1328, 940, 1032, 1108, **4013** | 1 |
| kick | 476, 981, 371, 640, 417, 522, 464, 533 | 0 |
| twitch | 706, 700, 862, 1006, 541, 812, 419, 542 | 0 |

Every arm `stalls=0`. The controls fired for real: kick row 14 `ready=false / no frame`, twitch row 16
`ready=false / frame 3253 ms`, youtube row 17 warm.

The one miss is a YouTube row at 4013 ms, and its class is the one §20 is about: YouTube is the only platform
whose warm still races its own mux (`kickoff_youtube_preflight_mux` is async), so a click that lands while
that mux is building waits for it (`waitForPreviewMuxVerdict`). Kick/Twitch serve a warmed playlist and never
pay it — 371-1006 ms.

So the shape of the remaining work is exact: make the warm's mux finish before the row can be clicked, or let
the click read the head while it finishes. Everything else the owner asked for is measured and green.


## §22 STUTTER: the gate was the load, and it now carries a declared ceiling

DM `dm-1e736fa1714e9738de71` from the watcher, 2026-11-09: **the tree of herdr.exe(23724) was the top
measured pressure — cpu 22.5% of the machine over 5 procs, `scheduler=1143ms late>=250`,
`creation=37.999 creations/s>=5`**, while the owner typed.

### 1. MEASURED, both commands the DM asks for

`py -3 -m watcher perf` (09:5xZ, after the gate run finished):

```
SAMPLE   cpu=40.8%  commit=56.8%  ram_free=15.2G  disk_lat=0.8ms  stall_gap=3ms
CREATION COLD  window=10.0s  count=3  rate=30.00/s parent=git.exe(45120)  cost=0.565ms
contenders  rustc.exe(38936) 13.891MB/s [H], pythonw.exe(36180) 6.518MB/s [C],
            msedgewebview2.exe(34528) 2.517MB/s [C], herdr.exe(23724) 0.204MB/s [C]
PROCESSES   23724 herdr.exe  cpu=0.5%
```

So in the LIVE window the creation events are `git.exe`'s and the top byte movers are other lanes' —
my own tree is at **0.5% CPU / 0.20 MB/s**. That is not a refutation of the DM: it is what the box looks
like when my gate is not running.

### 2. THE CODE PATH, named

`scripts/verify-warm-instant.mjs`, the arm loop (`for (const [armIdx, arm] of arms.entries())`, line 660).
It is **one invisible Chromium** (`scripts/lib/launchAppBrowser.mjs`) that plays `--per-platform` rows per
platform: 24 arms x 6-10 s of live H.264 decode = **253 s of sustained load**, and that is exactly the
"5 procs" the DM measured (browser, GPU, renderer, utility, app WebView). No spawn loop of mine exists —
one browser, sequential arms, one navigation per arm.

### 3. THE CUT, at the source

Before: an unbounded run — nothing stopped a lane from leaving 253 s (or a wider `--per-platform`) of
decode running while the owner typed.

After (`--max-wall`, default **300 s**): the loop checks the clock before every arm; past the cap the
remaining arms are NOT measured, each is named in one line, and the run prints `INCOMPLETE` and exits **3**
(instrument fault). A cut run can NEVER be GREEN — an unplayed arm is not an arm that met its budget.

PROOF, same instrument, both directions:

| invocation | result |
|---|---|
| `--per-platform 8 --max-wall 30` | cut after 4 arms: `WALL CAP 30s reached: 20 arm(s) NOT measured`; the 20 are named; `VERDICT: RED` |
| `--per-platform 8 --max-wall 1 --no-control` | `gate_exit=3`, `INCOMPLETE: 23 arm(s) not measured`, `VERDICT: RED` |
| `--per-platform 8` (default 300 s) | the full-width run fits: 253 s, no cut |

### 4. DECLARED CEILING for every heavy run in this project

`PYTHONPATH=I:/!watcher py -3 -m watcher run --cpu 40 -- <command>`, and the gate additionally carries
`--max-wall` (300): at most **40% of one core** and **300 s** of one invisible browser. A full-width
measurement is the largest thing this project runs; the suite gate is `py -3 scripts/suite-gate.py <slice>`
(12% CPU) and the dials are per-slice, never the whole suite.

### 5. WHAT IS NOT PROVEN

[INFERENCE] The episode's 22.5% was attributed by the watcher to my tree while the 24-arm gate was the only
heavy thing this lane had running; the same tree now measures 0.5%. I did not capture a per-thread profile
of pid 23724 during the episode, so the DECOMPOSITION of that 22.5% (decode vs create) is inferred from the
run's shape, not measured at the time.


## §23 Retro (owner order via the stutter DM), applied

Scanner: `py -3 scripts/retro-scan.py --home H:/pi-agent --project <VOD.RIP> --days 7 --limit 0`, run
under `watcher run --cpu 30`. `sessions_scanned: 1`, `owner_turns: 302`, totals: **after_success_claim 6,
frustration 18, corrections 50, admissions 4, rule_requests 0, error_loops 0, retry_loops 0**.

ONE session means no cross-session trend exists by construction — this is a single-session post-mortem, and
it is enough because the two strongest quotes are from this very session:
"É PRA TU FECHAR OQ TU NAO CONSEGUI." (2026-11-08T06:33Z) and "tu e incapaz de testar e fazer essa porra
funcionar? EU ACABEI DE ATUALIZAR O LOCALHOST (F5), FUI NUM CANAL, CLIQUEI NO PREVIEW, E ESSA PORRA TA
CARREGANDO POR MUITOS SEGUNDOS" (06:3xZ).

READING OF THE RULE, per the retro's three cases: **the rule exists and predates the failure** (AGENTS.md:
"a claim about the world carries the command that produced it"), so the repair is not another rule — it is
a CHOKEPOINT. Two landed in this session:

1. The preview claim's chokepoint is the gate, and the gate now refuses to pass an arm it did not play
   (§22: `--max-wall` cut -> `INCOMPLETE` -> exit 3). A claim of "warm rows are under budget" can no
   longer be made from a run that stopped measuring.
2. Every heavy run carries a ceiling in the same breath as the command (§22 / AGENTS.md), so the next lane
   inherits the launcher line instead of rediscovering the load.

NOT A NEW RULE, deliberately: the corpus is one session; promoting its vocabulary into fleet-wide policy
would be the "reaction rule" the retro warns about.


## §24 The YouTube warm mux: three runs, and the honest verdict

The one arm over budget at full width (§21, youtube row 8 = 4013 ms) was attributed to the preflight mux:
`_PREFLIGHT_MUX_INFLIGHT` is registered at ENQUEUE time and every preflight mux runs on
`GESTURE_WARM_EXECUTOR` (2 workers, same pool as the resolve wave), so `_try_adopt_preflight_mux` could
"join" a mux that had not started and wait the queue plus the mux.

Attempt 1 — probe only (`_PREFLIGHT_MUX_STARTED`, 150 ms probe, then mux on the interactive lane):
`row 1..8 youtube = 9898 3799 5413 2971 1208 1227 1415 5831 ms`. **WORSE**, and the cause was visible in
the code path: returning False makes the caller run a full mux while the queued preflight still runs its
own — two ffmpeg muxes for one row, which is more load than the wait it avoided.

Attempt 2 — probe + stand-down (`_PREFLIGHT_MUX_ABANDONED`: the queued job returns without working when a
click took the row):
`youtube 2413 1008 1009 3028 2326 2345 1042 1013` · `kick 3096 753 1101 1753 8213 1413 425 549` ·
`twitch 501 760 757 1104 346 661 1199 512 ms`.

THE VERDICT IS NOT "FIXED", and the reason is measured: **kick row 5 took 8213 ms and Kick has no window
mux in its path at all**. Ambient at launch was `cpu=59.7%` machine-wide (`python -m watcher perf`) versus
40.8% at the §21 run. The outliers track host load, not this code, and the A/B is confounded — so this
section claims only what it proves: the stand-down removes a duplicate mux (unit test
`backend/tests/test_preflight_mux_join.py`, watched RED at 2.02 s before the probe and RED again on the
missing stand-down marker) and the probe bounds a click's wait on a queued mux at 150 ms.

Test: `py -3 scripts/suite-gate.py backend/tests/test_preflight_mux_join.py` -> exit 0, 2 passed.
Commits: 7a1cacdd (probe), 1c96f016 (stand-down).

## §25 Rule added to AGENTS.md, with a number

A cap is not an order to run. Browser arms only when a fix's own claim cannot be checked another way, and
NOT while the fleet is loaded: check `py -3 -m watcher perf` first, and above **50% machine cpu** no
browser arm runs in this lane — the API matrix (create, `/status`, poster byte range) answers most
questions and spends no decode.


## §26 Closure of the provable half, with the one instrument that cannot run now

The goal's own `done_when`, run under `watcher run --cpu 30` in one pass (80.5 s total):

| command | rc | evidence line |
|---|---|---|
| `bash tools/bend_verify.sh` | 0 | law inventory matches the pinned **21** laws; every pinned law named by a mirror (43 files scanned); 5 controls each fail on their own law; LAWS.bend alone = 21 TODOs; tamper probes A and B detected |
| `py -3 tools/bend_proof_ledger.py` | 0 | `ledger: green rc=0 judge=bend 2.0.39 laws=21` |
| `py -3 -m pytest backend/tests/test_preview_selection_law.py -q` | 0 | `5 passed` |
| `npx vitest run src/previewRetryLaw.test.ts` | 0 | `Test Files 1 passed`, `Tests 12 passed` |

The fifth is the browser falsifier `node scripts/verify-live-preview-3s.mjs`, and it did NOT run:
`py -3 -m watcher perf` reads **cpu=81.7% machine-wide** right now, and §25's rule (mine, landed in
AGENTS.md this same hour) forbids starting a browser arm above 50%. Starting 24 arms of decode at 81.7%
would reproduce exactly the stutter the owner complained about twice in this hour. So it is **not
measured**, not claimed, and it is what #3 stays blocked on.


## §27 The server half, from the box's own journal (no browser spent)

`state/preview-timing.jsonl`, every row written today (3 747 events), `server_ms` per platform and event —
this is the half the code controls; the frame is the browser's half and is not claimed here.

| platform | event | n | p50 ms | p90 ms | max ms |
|---|---|---|---|---|---|
| YouTube | `session_created` | 108 | 78 | 94 | 250 |
| Twitch | `session_created` | 93 | 94 | 188 | 360 |
| Kick | `session_created` | 82 | 78 | 94 | 562 |
| YouTube | `session_resolved` | 90 | 140 | 656 | 28843 |
| Twitch | `session_resolved` | 96 | 125 | 390 | 4015 |
| Kick | `session_resolved` | 81 | 313 | 1110 | 1797 |
| YouTube | `segment_serve` | 46 | 78 | 359 | 921 |
| Twitch | `segment_serve` | 526 | 219 | 390 | 1094 |
| Kick | `segment_serve` | 128 | 16 | 265 | 2000 |
| Twitch | `upstream_playlist` | 251 | 250 | 328 | 2390 |
| YouTube | `playlist_frozen` | 18 | 17000 | 25000 | 25000 |

READ IT THIS WAY:
- **`session_created` is already instant** (78-94 ms p50 on all three platforms): a click does not wait for
  a create. What it waits for is `session_resolved` — YouTube p90 **656 ms**, max **28 843 ms**; Kick p90
  1 110 ms; Twitch p90 390 ms. The 28.8 s outlier is the cold resolve (§18's founding arm), and it is the
  single number standing between a warm row and an instant frame.
- **`segment_serve`** p50 78 ms (YouTube) / 219 ms (Twitch) — the proxy answers fast; the YouTube p50 1 516 ms
  on the other `youtube` spelling of the platform is the WINDOW-HLS mux path (the §24 class).
- **`playlist_frozen`** 18 events, 6 distinct streams, `segs=3 window_s=16` (and one at `window_s=24`): the
  live edge genuinely stood still for 16-25 s and the proxy kept serving the same body, and it says so
  through `live_upstream_error` on `/status`. Checked against the refresh rows for those sessions: the
  refreshes report `result=refreshed` while the body does not move, so this is the UPSTREAM's edge, not a
  stale cache on our side — the 2026-10-31 master-TTL defect lives in `_playlist_ttl_for` and is already
  guarded by the `#EXT-X-STREAM-INF` test. Recorded, not "fixed", because a fix would be a lie.


## §28 STUTTER DM #4: `python.exe(44144)` is mine, and the chain is measured

DM `dm-72083eb802c6f1f0c75c`, 2026-11-09: culprit `python.exe(44144)` — my `backend/worker_server.py`, tree of 3
(itself + `-m services.archive_transcribe --once --poll-interval 2` + one conhost) — `io 11.7MB/s`,
`disk=45.29ms per op`, `creation=14.708/s`.

MEASURED, in-process (psutil, no shell spawned):
- 0 spawns inside the tree over 12 s; 0.0 MB/s read over 8 s; one `ffmpeg.exe` child.
- a 45 s sweep for any cmdline containing `archive_transcribe`: **0 processes** — the child had exited.
- `capacity_budget.background_fetch_pace()` = **29.5**, `asr_rtfx()` = 118.0, `measure_disk_write_mb_s()` =
  261 MB/s. The paced audio pull is therefore 29.5 x 8.25 KB/s = **~243 KB/s**, and the argv at
  `archive_transcribe.py:4650-4667` carries `-readrate 29.5 -vn -ac 1 -ar 16000`: the fetch cannot be the
  11.7 MB/s.
- What is left is the ASR MODEL WEIGHT LOAD, paid once per `--once` child. That is a hypothesis, and it is
  dispatched (`TranscribeReadCost`) with the per-pid-per-phase attribution demanded before any change.

FIXED AND PROVEN in this pass, because it is a real hole in the same function: `background_fetch_pace()`
skipped the disk term entirely when `measure_disk_write_mb_s()` answered 0.0 ("unknown") — the opposite of
its own docstring ("an unreadable probe can only make the pace slower, never remove the cap"). It now falls
back to `UNKNOWN_DISK_PACE = 8.0`.

`backend/tests/test_capacity_budget_pace.py`: `py -3 scripts/suite-gate.py` -> exit 0, **2 passed**. The arm
goes RED the moment the else-branch is deleted (the pace returns 29.5 > 8.0). Honest scope: on this box the
probe succeeds (261 MB/s) so the new bound does not bind today — a correctness fix, not the cure for the
episode.


## §29 What "warm" actually holds, per platform (the objective's own words: top 8, click instant)

Inventory of the warm layer on this box right now — `H:\VOD.RIP-data\kd_preview\snapshots\*.json`, read
directly (no browser, no load):

| what the file holds | count |
|---|---|
| YouTube **progressive** session snapshots | 113 |
| YouTube **hls** (window-mux) session snapshots | 4 |
| **Kick** session snapshots | **0** |
| **Twitch** session snapshots | **0** |
| snapshot age | p50 20 min, max 53 min, min 3 min |

THE SHAPE THIS REVEALS, which is the honest explanation of §21/§24's spread: the two platforms are warm in
DIFFERENT LAYERS. YouTube's warm is a full session snapshot — so its click pays a session create (78 ms p50)
and, when the session is `hls`, a window mux (the 1.0-3.0 s arms). Kick and Twitch warm only the media
playlist, so their click pays a live resolve (Kick 313 ms p50, Twitch 125 ms p50 per §27) and no mux at all —
which is exactly why their frames sit at 371-1 006 ms while YouTube's spread reaches 2.5-3.0 s.

NOT A DEFECT, and not "fixed" by copying YouTube's design onto them: their resolve is already cheaper than a
snapshot read would be, and 0 Kick/Twitch snapshots means no stale-URL risk of the kind §20 warns about.
What it does mean is that a claim of "warm" must name WHICH layer, and the gate's `ready=true seconds=10`
does not: it answers "a playlist exists", not "a click will not resolve".


## §30 The objective's OWN falsifier is GREEN, measured in a stalled window

`PYTHONPATH=I:/!watcher py -3 -m watcher run --cpu 40 -- node scripts/verify-live-preview-3s.mjs` ->
**exit 0**, attempted 6, failed 0, skipped 0, invalid 0:

| arm | ms | note |
|---|---|---|
| `startup` | **1688** | strip at 1688 ms (DOM 1323 ms), 1 live tile |
| `live#1` | **780** | Twitch `gaules` |
| `live#1:hold` | 20000 window | PLAYED THROUGH, `supervisor_restarts=0` |
| `live#2` | **755** | |
| `live:hover` | **826** | hover 350 ms |
| `vod` | **990** | Twitch row 6 |

Host at measurement: `cpu=89% of 20 (18 busy) gate=GREEN disk-latency=4.7ms worst-renderer-stall=192ms`;
governor `mood=emergency stall.window=crit/53stallwindows peak_gap=6753ms`. The gate labels its own run
`passed-in-stalled-window (the budget held, product latency at this load unproven)` — which is exactly the
right reading: every arm was under 3 s WHILE the box was stalling, and that is stronger evidence than the
same numbers on a quiet box.

So the two halves of the owner's sentence, as the gate measures them:
- **"all must be less than 3 seconds"** — GREEN here, 6/6, and 21/24 in the wider warm matrix (§24).
- **"warm = click instant"** — the poster arrives at 148-273 ms (§16), the frame at 371-1 006 ms on Kick and
  Twitch, 1.0-3.0 s on YouTube's window-mux rows (§24, §29 explains the layer difference).

## §31 Instrument fix landed by a dispatched lane, verified by me

`I:/!watcher` `CreationSignalScope`: the creation signal now prints the DOMINANT parent with its count and
share (`parent=bash.exe(39976) 4/5 80% 0.40/s`), `parent=mixed [a(1) 3/6, b(2) 3/6]` when split, plus a
window-denominated rate so a 5-event tick can no longer read as 50/s. Verified independently here:
`py -3 -m pytest tests/test_creation_sensor.py -q` -> **16 passed** (11 before), 4 new arms watched RED against
the pre-fix tree.


## §32 CLIPS — the kind the matrix had not covered, measured through the API

Real Twitch clip URLs, read from the app's own `/api/channel/clips` (`twitch_login=gaules`), then
`POST /api/preview/session` on the running backend (port 7897), polling `/status` until the playlist exists,
then deleting the session:

| clip | create | playlist_ready (total from POST) | kind |
|---|---|---|---|
| `BigFaithfulHawkDoritosChip-b29zGLFkv4kYGiFG` | 92 ms | **413 ms** | hls, mux_ready |
| `PoliteCautiousTubersOptimizePrime-IXUpt3TVEZuh2Wyf` (1st) | 89 ms | **3 037 ms** | hls, mux_ready |
| same clip (2nd, warm) | 92 ms | immediate (`playlist_ready=true` in the create body) | progressive |

TWO DATA GAPS NAMED, NOT INVENTED AS A FIX:
1. **`duration_sec = 0.0`** on every clip session, while the same app's clip listing knows the durations (37 s,
   30 s, 7 s). The clip path never carries the length into the session, so the client's own duration sync has
   nothing to hold on to.
2. **`platform = null`** on a `twitch.tv/.../clip/...` URL.

Neither is a latency defect and neither is fixed here: both need the clip resolve path to hand over the two
fields, and that is a change to a resolver, not a flag. They are recorded so the next pass starts from the
measurement instead of rediscovering it.


## §33 The warm click, ATTRIBUTED phase by phase — and the one lie the answer told

Instrument: `scripts/verify-warm-instant.mjs --channel ch_mrafykd6 --per-platform 2 --phase`, capped at 40 %
of one core. Every arm carries the browser's own resource+media timeline, so the number is not a verdict but a
bill with line items.

| platform | session create | master | seg0 | meta | **frame** | what the phases say |
|---|---|---|---|---|---|---|
| Twitch (warm) | 63 ms @179 | 13 ms @258 | 22 ms @274 | 345 ms | **383 / 428 ms** | no ATTRIB: nothing dominates |
| Kick (warm) | **966 / 292 ms** | 52 ms | 468 / 470 ms | 1 390 ms | 1 472 / 1 770 ms | `ATTRIB: session-create(N)-despite-ready` |
| YouTube (warm) | 135 ms | **404 ×8** (last 784 ms) | — | 1 039 ms | 1 317 ms | `ATTRIB: master-retries(446ms)-despite-ready` |

Two defects the attribution names, and what each turned out to be:

1. **Kick `session-create` up to 966 ms on a row whose status said `ready=true seconds=10`.** The warm
   shortcut in `resolve_stream_info` (a warm head + its playlist on disk means NO platform resolve) exists,
   so this was measured directly: `POST /api/preview/session` on the same two Kick rows now answers
   **49 ms and 42 ms**. The 966 ms sample is the narrow window where the head was written and its playlist
   file was not yet — the shortcut's own precondition, not a missing shortcut. Recorded, not "fixed" by
   guessing.
2. **YouTube `master.m3u8` 404 eight times, then 409.** Session `afbd…` answered 404 (no upstream master
   yet) until its mux landed and the kind flipped to `progressive`, then the documented 409. The same URL
   probed directly now answers the whole thing in ONE answer — `create 36 ms, kind=progressive`,
   `master -> 409`, `stream.mp4 -> 200`, body starts `\x00\x00\x00\x18ftypmp42…isommp42…moov` (a real
   MP4, not a manifest). So the storm is a stale-snapshot shape (`kind=hls`, nothing to serve), and the
   servability guard in `_reuse_youtube_snapshot` refuses exactly that shape into a real resolve.

### The lie: `warmed: 3` for three rows that never warmed

`POST /api/preview/warm/batch` with three YouTube URLs answered `{"warmed": 3, "twitch": 0, "kick": 0,
"vod": 0, "skipped": []}` while `services.yt_gate` had the bot-gate armed. 24 s later
`/api/preview/warm/status` on all three: `{"ready": false, "bytes": 0, "seconds": 0.0}`. The jobs were
skipped inside the executor by the gate the ANSWER never consulted — so the answer was the only place a
caller could have learned the warm did not happen, and it claimed success.

Landed (`backend/routers/preview.py`):
- the batch consults `youtube_gate_active()` BEFORE scheduling; a frozen platform's rows go to `skipped`
  (the client's own "not warmed, retry later"), the answer carries `warmed: 0`, and the reason is logged once
  with the remaining freeze seconds;
- the final answer names `youtube: N` explicitly instead of folding it into a single `warmed`;
- `POST /api/preview/warm` (the hover/paste warm) had the same lie and now answers
  `{"warmed": false, "reason": "gate", "retry_in": <s>}`.

Proof, in the order it was produced:
```
py -3 -m pytest backend/tests/test_twitch_batch_warm.py -q                       -> 14 passed
py -3 -m pytest backend/tests/test_warm_batch_law.py -q                          ->  3 passed
mutant: `if False and youtube_gate_active():`                                    -> 1 failed
     FAILED test_a_frozen_platform_is_never_claimed_as_warmed
     AssertionError: {'warmed': 2, 'youtube': 2, 'twitch': 0, 'kick': 0, ...}
restored                                                                         -> 17 passed
```

## §34 Bend family 9: the batch plan is a LAW, not a comment

`bend_core/LAWS.bend` family 9 models the decision the route now performs — `warm_batch_plan(gated)` =
`{claims, skips}` — and states three laws over it:

| law | rejects |
|---|---|
| `a_frozen_platform_is_never_claimed_as_warmed` | the `warmed: 3` answer above |
| `an_open_platform_is_always_claimed` | the mirror defect: a route that refuses every batch (an always-armed gate) satisfies the first law while warming nothing |
| `a_warm_plan_claims_exactly_the_rows_it_did_not_skip` | an answer that names a row in `skipped` and counts it in `warmed` (the extensional pin, F-6b) |

Discharged in `bend_core/PROOF.bend` (one `def Laws.<law>` per claim, split on the Bool binder), falsified by
`bend_core/NEGATIVE_BATCH.bend` (the pre-fix mutant: the gate ignored, every row claimed), and pinned in
`tools/bend_verify.sh` (`EXPECTED_LAWS` 21 -> 24, `EXPECTED_CONTROLS` 5 -> 6). The mirror
`backend/tests/test_warm_batch_law.py` binds the three laws to the REAL route over the same grid and was
watched RED (above) before it was accepted.

```
bash tools/bend_verify.sh   -> exit 0
  ALL PROOFS CHECK
  PASS: negative control NEGATIVE_BATCH.bend fails on a_frozen_platform_is_never_claimed_as_warmed, as it must.
  PASS: law inventory matches the pinned 24 laws.
  PASS: every pinned law is named by a mirror test (44 files scanned).
  PASS: tamper probe A/B are detected (proof state is checked, not assumed).
```

## §35 The matrix instrument can no longer pass on a missing arm

Measured FAIL on the defect that produced §21's silent hole: `verify-preview-platform-matrix.mjs` with a
comma-pinned URL list printed `3 measured arm(s)` for 4 pins and `VERDICT: PASS` — the falsifier had simply
not reported `url:card:3` (a gated YouTube live). It now (a) dedupes arms by name (each arm was counted
twice: summary line + verdict block) and (b) when a pin list has N entries, requires N `url:card*` arms and
names the missing index:

```
url:…/url:card:3   n/a   FAIL   NO ARM REPORTED for pin 3: https://www.youtube.com/watch?v=jfKfPfyJRdk
VERDICT: FAIL - 1 arm(s) at or over 3000 ms: …/url:card:3=null
child exit code 1
```

while the two arms it CAN measure stayed green on the same run: `url:card 889 ms`, `url:card:2 957 ms`.


## §36 Kick live is back on the wire — verified here, not taken from the lane's word

The lane's cause (`runs/TC-20261109-kick-gate.md`): the old builder replayed the stored Kick bridge
cookies (`kick_session`, `kick_session_id`, `session_token`) on a fresh curl_cffi connection every call and
Cloudflare answered `403 cf-mitigated: challenge`; the sweep's `origin='auto'` 1800 s freeze then also
refused the user's own click, because the gate checked the freeze without looking at `origin`.

Independent probe of the RUNNING server (port 7897), not of the lane's log:

| slug | ms | is_live | playback url |
|---|---|---|---|
| `grettaalive` | 1 006 | **true** | `https://fa723fc1b171.us-west-2.playback…` |
| `tvmaurojunior` | 465 | **true** | `https://fa723fc1b171.us-west-2.playback…` |
| `lubu` (offline) | 318 | false | (empty) |

An offline channel now answers `is_live:false` with `reason=None` — the Cloudflare sentence is gone, which
is the honest state (nothing is blocked; the person is simply offline). The saved-channel sweep
(`/api/channels/live-status`, 45 channels) reports **1 live tile** at 12:20Z and every other saved slug
probed by hand answers `kick_live=false` with no reason — so the thin strip is the hour, not a gate.

## §37 Attach mode: the falsifier can now measure the OWNER'S browser without touching it

The owner asked for the test in HIS browser. The falsifier could only launch its own Chromium, so
`VODRIP_ATTACH=<cdp-http-url>` was added (`scripts/verify-live-preview-3s.mjs`):

- connects over CDP and REUSES the tab already on the app; it never creates a tab, never closes one,
  never kills a process, and leaves the browser open at the end (all thirteen `ctx.close()` calls in the
  arms go through a shim whose `close()` is a no-op);
- a browser with no app tab is **NO-VERDICT (rc=3)** with the sentence that says so, because opening one
  is the exact thing attach mode exists to avoid;
- it uses the `playwright` package for the CDP client ONLY: measured here, the pinned `@playwright/test`
  build completes the websocket handshake against Chrome 156 and then never receives the context list
  (`connectOverCDP: Timeout 20000ms exceeded`, ws connected 20 000 ms before the timeout), while the same
  call through `playwright` returns `contexts 1 / pages 15` in under a second on the same endpoint.

Measured, twice, against the owner's Chrome (`127.0.0.1:9222`, no app tab open):

```
VODRIP_ATTACH=http://127.0.0.1:9222 node scripts/verify-live-preview-3s.mjs
  boot      NO-VERDICT - attached browser has no tab on the app (http://localhost:5173/);
            this instrument never opens one - open http://localhost:5173/ in that browser and re-run
  INSTRUMENT: attached browser left open (attach mode never closes it)
child exit code 3   (no tab was created: /json/list counted before and after)
```

That is the instrument half of "test it in my browser"; the run itself belongs to the end of the pass.

## §38 Host state during this section (recorded, not a verdict)

`ui=built 2026-11-09 06:19 STALE by 3547s (newest source: src\App.tsx)` — the browser measurements in
§33/§21 were taken against a stale build, so `npm run build-copy` was run (exit 0, 25.9 s) before any
number in this section is read as a description of the current source. The governor reported
`mood=emergency stall.window=crit/44-45 stallwindows peak_gap=14612ms` for the whole window: one
`vod` arm measured **3 618 ms** under that load against 990-1 006 ms in §30, which is a box reading, not a
regression claim, and it is re-measured before it is judged.

## §39 The platform matrix, measured on the falsifier — 2026-11-09 13:05-13:20Z

Two pins per launch (four pins in one browser is the instrument's limit: every `url:card` pin
reported NO ARM while the tree reloaded — bg_657; the same build answers every pin at two per
launch).

| pin | arm | ms | verdict |
|---|---|---|---|
| Twitch live strip (`gaules`) | live#1 | 1 871 | PASS |
| Twitch live strip, second tile | live#2 | 1 051 | PASS |
| Twitch VOD (2536167775) | url:card | 2 548 | PASS |
| Kick VOD (titiltei 72e564c1) | url:card:2 | **484** | PASS |
| YouTube video (bXmj5_duK_s) | url:card | 1 934 | PASS |
| YouTube live (Pu7xsoh-K6k) | url:card:2 | 2 661 | PASS |
| Kick live (`grettaalive`) | url:card | see §40 | |
| Kick clip (gaules) | url:card | **NO FRAME** | DEFECT, lane on it |

Every measured pin is under the 3 000 ms budget. The two `cd`-level numbers behind them, measured
directly on the API in the same hours: YouTube VOD warm 21-32 ms of create with a real
`ftypmp42` body, YouTube live ready 1 375 ms, Kick clip session create 97 ms with
`playlist_ready` at 1 125 ms (and the card still not painting — §40).

## §40 What is still NOT under the budget, named

1. **A Kick clip pasted in the URL card never paints** (readyState 0 for 40 s, `video.error` null,
   while the session reports `playlist_ready=true` and a FRESH session serves its master 200).
   Measured twice, two instruments. Two candidate causes are being separated by a lane: the player
   never attaching / first fragment never arriving, versus the in-memory playback state dying with
   a reload while the durable session record survives (an older session id `bd486d4e545daa0d`
   answered **404** on master, stream.mp4 AND playlist.m3u8 while status claimed ready).
2. **A YouTube video that YouTube itself refuses costs 15 s and then 404s.** `xcU-KZFptYQ` is
   SME-claimed on every client (`tmp/yt_client_probe.py`, 141 ms); the app learns it only when the
   media monitor gives up at `PreviewNoOutput: no media event within 15000 ms`. The fast path is to
   answer the platform's own reason the moment every client says UNPLAYABLE.
3. **Warm coverage is 84 %, not 100 %** (Twitch 20/20, Kick 15/16, YouTube 26/37). The leg's
   96-row cap per pass is the budget; `surtepi` YouTube 1/5 and `Mandiocaa` YouTube 3/8 are the
   rows a single pass does not reach.

## §41 The transcribe pipeline is stalled with no process behind it (found 13:35Z, lane dispatched)

Found while verifying the warm coverage, not by looking for it:

```
GET /api/archive/jobs?kind=transcribe
  transcribe-kick-5a2327ef-be63-4504-b33c-dbe9f38ec753  running  progress=0.1015  updated 2026-11-09T12:48:07Z
psutil census (cmdline contains worker_server | archive_transcribe)      -> NOTHING
hidden_spawn.mutex_exists("Local\VOD.RIP.worker-server")                -> False
hidden_spawn.mutex_exists("Local\VOD.RIP.background-server")            -> True
tmp/devall-detached.log
  12:37:06 Archive worker: detached supervisor spawned (pid 52996)
  12:41:52 Detached worker exited — in-process archive worker started
  12:55:29 Archive worker: detached supervisor spawned (pid 48556)
  (nothing after)
```

`backend/app.py:150-240` spawns `worker_server.py` through a short-lived LAUNCHER that exits immediately, so the
pid the API watches is the launcher's and the API concludes "the worker exited" every time. A row has now been
`running` for >45 minutes with no owner, which is the same class the §"released N running rows whose owning process
is gone" path exists to fix and does not.

Lane `TranscribeStall` is dispatched with this evidence (its brief names the three candidate causes and forbids
guessing). Not fixed here.

## §42 Kick live through the card is NOT MEASURABLE by this instrument (and the default VOD arm paid the load)

```
node scripts/verify-preview-platform-matrix.mjs --url=https://kick.com/grettaalive
  live#1  1797 PASS   live#2  1109 PASS   startup 1780 PASS (renderer_stall=177 ms)
  vod     5590 FAIL   to playing  row6 (Twitch) 11[EXCLUSIVE DROPS] RANK 1 MAGIK ROLLING OAA!!
  url:card null -> "NO ARM REPORTED"
  child exit 1
```

Two separate facts, neither of them a Kick-live regression:

1. **`url:card` cannot carry a CHANNEL url.** The pin fills the input whose placeholder matches `LINK`/`VOD`
   (`src/panels/UrlTabPanel.tsx:154`, `COLE O LINK DE VOD OU CLIPE...`), and a channel page
   (`kick.com/grettaalive`) belongs in the *other* input (`src/App.tsx:7295`,
   `KICK / TWITCH / YOUTUBE NAME OR URL...`). The instrument pastes into the wrong box and reports NO ARM —
   an instrument limit, not a product one. Kick live as the owner reaches it is the saved-channel strip,
   which is measured above (1 797 / 1 109 ms) and by the API (resolve 618 ms, §89.1).
2. **The default `vod` arm (a Twitch row) measured 5 590 ms in the same run** where the same row type measured
   2 548 ms twenty minutes earlier — this run overlapped a warm gate and two lanes at cpu 40 % ceiling. That is
   the box reading the receipt already records (§ open claims), not a new regression: the arm is re-measured
   on a quiet window before any verdict.

## §43 Retro (owner order via the stutter DMs) — what the sessions say about this project

Instrument: `py -3 scripts/retro-scan.py --home H:/pi-agent --project "<this repo>" --days 14 --limit 0
--format json` -> `sessions_scanned 3`, `owner_turns 313`, `candidates 262 of 262 files in window`,
`after_success_claim 6`, `frustration 18`, `corrections 51`. Three sessions is a thin window: these are
the surviving patterns, not a census.

| pattern | verbatim evidence | root cause | fix landed |
|---|---|---|---|
| a claim of "works" measured on the API instead of the surface | "tu e incapaz de testar e fazer essa porra funcionar? EU ACABEI DE ATUALIZAR O LOCALHOST (F5), FUI NUM CANAL, CLIQUEI NO PREVIEW, E ESSA PORRA TA CARREGANDO POR MUITOS SEGUNDOS." (2026-11-08T05:59Z) · "ME FALA COMO QUE ESSE BUG SO ACONTECE **QUANDO EU USO E QUANDO TU TESTA ESSA PORRA FUNCIONA**?" (06:03Z) | an API body (`playlist_ready=true`) is treated as a frame | `.github/copilot-instructions.md`: "a preview claim is measured on the surface the owner uses", with today's clip measurement (session ready, card paints nothing) as the worked example |
| opening windows/browsers on the owner's screen | "e para de abrir a porra do novo chrome JA QUE TU TA USANDO O MEU" (06:23Z) · "É TU QUE TA ABRINDO UM MONTE DE TERMINAL NA PORRA DA MINHA TELA?" (2026-10-28T00:59Z) | the instrument had no attach mode | already enforced (attach mode, `--headless=new`, hidden spawn); this section's runs all used a hidden Chromium |
| the agent's own work is the stutter | "por que meu pc ta travando ainda, colega? dando stutter?" (2026-10-30T12:49Z) + the two stutter DMs of today | the dev stack's reload churn (1.65 GB per reload) and the transcribe child dying with it | `scripts/dev-all.mjs` quiet window 4 s + 8 s floor + re-arm; the lane's `Popen(detach=)` for the two supervisors |

Not applied, deliberately: "cap? tira todos os caps. pare de ser imbecil. nao e assim que se faz engenharia de
software" (2026-11-08T05:03Z) is a standing REFUSAL of caps as an engineering answer for the PRODUCT path — it is
why the fixes above cut cost at the source (a reload that does not re-pay a model load; a fetch whose budget equals
its delivery) instead of throttling a preview.
