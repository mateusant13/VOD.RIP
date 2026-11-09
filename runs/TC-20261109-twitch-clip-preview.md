# TC-20260909 · Twitch clip preview: a stale refusal was blocking a working path

Owner requirement under test: *"from the first click of the user on the frontend,
the previews of anything even livestreams, occur in less then 3 seconds"* —
"anything" includes clips, which is one of the four kinds in the 12-cell matrix
(kick/twitch/youtube × live/vod/video/clip).

## §227 The finding (measured, not inferred)

An eight-shape content probe of `POST /api/preview/session` against the running
server, 2026-11-09, one row per URL shape a person can paste or click:

| platform | kind  | status | ms  | what came back                                          |
|----------|-------|--------|-----|---------------------------------------------------------|
| kick     | vod   | 200    | 92  | session + `/api/preview/hls/<sid>/master.m3u8`           |
| kick     | live  | 400    | 5   | "Not a Kick VOD URL" (channel pages resolve on another route) |
| twitch   | vod   | 200    | 507 | session + master                                          |
| twitch   | live  | 200    | 92  | session + master                                          |
| twitch   | clip  | **400**| 5   | **"Twitch clips are not supported for preview"**          |
| youtube  | video | 200    | 23  | session + master, duration 7 182 s                        |
| youtube  | live  | 200    | 88  | session + master                                          |
| youtube  | short | 200    | 87  | session + master                                          |

The clip row is the only refusal, and it was stale: `resolve_stream_info` has
resolved `clips.twitch.tv/<slug>` on the signed GQL path
(`get_clip_signed_variants_sync`) and returned `kind="progressive"` ever since —
the router's own comments elsewhere say *"For progressive sources (Twitch clips)
the master is a single MP4"*. The 400 was added 2026-10-11, when the clip URL
drained into the Twitch VOD chain and answered 500 after 8,034 ms; the resolve
was fixed and the guard was not.

## §227.1 The rejected design, and why it was rejected

First attempt (written, measured, then deleted): resolve the clip through GQL
(`get_clip_info_sync` gives `vod_id`, `offset_sec`, `duration`), rewrite the URL
to `twitch.tv/videos/<vod_id>` and pass `crop_start=offset`,
`crop_end=offset+duration`. It answered 200 and resolved in 703 ms — but the
served playlist was **the whole parent VOD**:

```
#EXT-X-TWITCH-TOTAL-SECS:1887.0
segments 190  total_sec 1887.0  first5 [3, 10, 10, 10, 10]
```

`trim_timeline` is True only for `dash_window_hls` (YouTube DASH window mux), so
for a Twitch HLS session the crop is metadata the player never receives. A clip
click would have started playback at second 0 of a 31-minute stream — the wrong
content, silently, which is worse than the honest 400. Deleted.

## §227.2 The fix: delete the guard

`backend/routers/preview.py` — the refusal block is replaced by a comment
naming the measured history. No new code path: the clip already flowed to
`resolve_stream_info`, which builds a progressive MP4 session.

Proof against the live Twitch API through the real app (TestClient, no mocks):

```
status 200  kind progressive  resolve 452 ms
playback_url /api/preview/hls/<sid>/stream.mp4
master.m3u8  -> 409 {"detail":"Preview session is progressive…"}
stream.mp4   -> 206  content-range bytes 0-65535/13358065  video/mp4
first bytes  -> contains 'ftyp' (a real MP4)
```

13,358,065 bytes is the clip itself — the parent VOD is ~600 MB, so the byte
total is what separates "the clip" from "the stream it came from".

## §227.3 Tests

* Deleted `test_router_rejects_a_twitch_clip_fast_and_explicitly` — it pinned
  the removed refusal.
* Added `backend/tests/test_preview_twitch_clip_e2e_real.py` (real network,
  `VODRIP_E2E_REAL=1`): asserts `kind=progressive`, a `/stream.mp4` playback
  URL, **206** with a total between 1 MB and 60 MB, `video/mp4`, and `ftyp` in
  the first bytes. Green: `1 passed in 4.17s`.
* A mocked router test was written first and discarded: a `SimpleNamespace`
  fake session has to mirror every response-model field
  (`variant_entries`, …), which is a test of the fake, not of the product. The
  bytes are the contract.

## §227.4 Machine state during the measurements (why the 3 s gate was not re-run)

`python -m watcher perf` during this work: `cpu=85.8%`, `commit=62.1%`,
`I: busy=91.9%`, contenders `ffmpeg.exe` ×2 (17.6 % and 10.0 % CPU) plus a
scheduled-task scanner `pythonw.exe(27476)` =
`H:\codeintel-worktrees\triad-milestones-20261105\tools\worktree_maintenance.py --run --quiet --low-priority`
at **494 MB/s** read on C:.

The standing latency gate re-ran once and refused its own numbers:
`measurement class: CLASS-INVALID (the governor reports a crit window
(mood=cruise stall.window=crit/28stallwindows peak_gap=1206ms))`. That is the
instrument working as designed — a latency claim taken inside a critic window
is not a claim. The clip probe above is load-immune (it asserts content, not
time), which is why it could run inside the same window.

## §227.5 The 12-cell matrix: one command, real pins

The matrix is the owner's own list (kick/twitch/youtube × live/vod/video/clip),
and it needs pins that exist in this box's archive, not invented ones. These
were read out of `/api/archive/videos` on 2026-11-09 (`content_kind` in
`live|vod|video|short`, where `short` is the clip cell for YouTube; Kick and
Twitch clips use the clip/parent URLs below):

| platform | cell  | pin |
|----------|-------|-----|
| kick     | live  | live strip tile (gate's own `live#`/`live:hover` arms) |
| kick     | vod   | `https://kick.com/sorrisolol/videos/87f48a31-6d93-4235-9748-d14ffbe43aa5` |
| kick     | clip  | `https://kick.com/<slug>/clips/clip_<id>` |
| twitch   | live  | live strip tile (`kingsman265_twitch` is live most nights) |
| twitch   | vod   | `https://www.twitch.tv/videos/2923631744` |
| twitch   | clip  | `https://clips.twitch.tv/ColorfulBlindingEmuPicoMause-2ZWixeGOPIGpLrTL` |
| youtube  | live  | `https://www.youtube.com/watch?v=sVfLiVU8YD0` (when live) |
| youtube  | video | `https://www.youtube.com/watch?v=LSfGpKm0Fr4` |
| youtube  | short | `https://www.youtube.com/shorts/OIdyl7UN7fc` |

Run one platform per launch, comma-separated pins, medians over reps:

```
VODRIP_URL_PIN="<vod>,<clip-or-short>" \
VODRIP_PIN_LIVE="<channel>" \
node scripts/verify-live-preview-3s.mjs          # per platform
node scripts/verify-warm-instant.mjs --reps 5 --phase
```

`VODRIP_URL_PIN=a,b` measures both pins in ONE launch (`url:card:1`,
`url:card:2`). The budget is judged on the MEDIAN (`--reps`), never on a single
sample: the same build measured 774 ms and 1 133 ms on the same arm (§226).
A run that prints `measurement class: CLASS-INVALID` is not evidence — the
governor reported a critic window during it (§227.4).

## §228 Where the warm first frame actually goes (phase run, 24 arms)

`node scripts/verify-warm-instant.mjs --phase --reps 1`, 2026-11-09, 24 warm
arms (8 rows × 3 platforms) plus 3 cold controls, machine at 37 % CPU. The
instrument prints the browser's own request timeline per arm, so the phases are
additive, not guesses:

| phase (median across the rows of that platform) | youtube | kick | twitch |
|---|---|---|---|
| `session` (POST create → response) | 67-163 ms | 97-241 ms | 170-234 ms |
| media bytes (`prog` stream.mp4 / `master`) | 15-44 ms | 11-94 ms | 9-16 ms |
| first segment (`seg0`) | — | 8-30 ms (disk) | 8-51 ms |
| **`meta` (loadedmetadata)** | **251-806 ms** | **405-1057 ms** | **326-449 ms** |
| `canplay` | meta + ~20 ms | meta + ~30 ms | meta + ~20 ms |
| **`frame` (first painted frame)** | **613-1136 ms** | **558-1216 ms** | **624-985 ms** |

Medians of the measured `frame`: youtube 950 ms, kick 938 ms, twitch 716 ms.
All 24 warm arms were `ready=true seconds>=5` (the warm window holds) and
`stalls=0`; all 3 cold controls missed the budget as expected. `VERDICT: RED`
against the 400 ms ceiling.

Reading: the bytes are already fast (session + manifest + first segment ≈
100-300 ms), and the frame lands 250-900 ms later. That gap IS the browser's
demux of the MP4/TS head plus decoder warm-up of the first frame — not a proxy
phase. A lever that shaves it must change what the first frame decodes
(resolution of the first variant) or how (MSE preroll), and it has to be
measured with `--reps` because the same build has measured both 774 and
1 133 ms on one arm.

### §228.1 Two server-side defects the same run attributed

1. **`session-create(NNNms)-despite-ready`** — three warm rows created their
   session in 233/234/241 ms although `/api/preview/warm/status` said ready
   before the click. One kick arm went to **2 087 ms** and then paid
   `master-retries(3 632 ms)`, landing its first frame at **6 712 ms** — the
   only arm of 24 that blew the hard 3 s budget.
2. **`seg2` answers 404 at ~+4.6 s on 8/8 Kick arms.** A sequential walk of the
   same session (`seg0`…`seg5`) answers **200 for all six** (`seg0` 12 ms from
   the disk head, `seg1`-`seg5` 175-819 ms each from upstream), so the 404 is
   the player re-requesting a segment id that a playlist rotation had already
   dropped — `resolve_upstream` raises `ValueError` → 404. The player recovers
   (stalls=0), so this costs a retry, not the frame.

### §228.2 The `session-create` leg, measured from the server

Three back-to-back clicks on one Kick URL whose warm status said ready before
the first one (`ready=true bytes=359644 seconds=10 playlist_cached=True
height=160`):

```
run0  create_ms=1154  server: session_created 78 ms, session_resolved 953 ms
run1  create_ms= 297  server: session_created 78 ms, session_resolved 141 ms
run2  create_ms= 299  server: session_created 78 ms, session_resolved 125 ms
```

So the warm reuse does work (no GQL resolve in the log; the 190-240 ms the
gate attributes to `session-create` is HTTP + client polling, not a cold
resolve), and the 2 087 ms arm was a row whose head was NOT on disk — the one
case that then also paid `master-retries`.

Second consequence, and it kills a planned lever: **the warm head is 160p**, and
the first frame still lands at 558-1 216 ms. Resolution of the first variant is
therefore not the cost; the demux/decoder warm-up is, whatever the pixels.

### §228.3 The 2 087 ms arm: NOT REPRODUCED (and what it was not)

The arm that blew the hard budget (`kick 5b83a497`, `session 2087ms@266ms`,
`master x2(last=6445ms)`, `ATTRIB: master-retries(3632ms)`) was probed directly.

* Same URL, session created from the API: `session_created 78 ms`,
  `session_resolved 438 ms`, `master.m3u8` 200, and the whole media playlist
  walked `seg0`…`seg5` = **200 for all six**.
* Three back-to-back creates on a sibling URL: **1154 / 297 / 299 ms**, each
  with `session_created 78 ms` on the server (§228.2).
* `vod_head_status` is not the culprit: `ready` is only true when
  `_vod_head_meta` finds the body file, the meta file, a size above
  `_VOD_HEAD_MIN_BYTES` **and** an mtime inside `_VOD_HEAD_TTL_SEC`. A status
  that says ready cannot be pointing at an evicted file.

So the arm is an outlier under machine contention (that run overlapped two
`ffmpeg.exe` heavy jobs and a scheduled-task scanner at 494 MB/s, §227.4), not a
cold resolve and not a stale index. `PREVIEW_EXECUTOR` has 12 workers and the
gate opens 8 rows at once, so starvation was not the mechanism either. Recorded
as NOT-REPRODUCED rather than "fixed": nothing was changed for it, and a
re-measure on a calm box is what would tell whether it recurs.

## §228.4 What is still open, precisely

* **#41 (400 ms ceiling)** — the frame's cost is `meta` (demux of the first
  segment) + decoder warm-up: 250-900 ms measured after the bytes arrive in
  100-300 ms. The warm head is **160p**, so resolution is not the lever. A
  candidate that has NOT been measured yet: serve the warm first seconds as a
  progressive MP4 (`stream.mp4`, the path clips already use) instead of TS
  segments, so the element's native demuxer replaces hls.js's TS parse. That
  needs its own `--reps 5` A/B before any claim.
* **#39** — needs the owner's tab on 9222 (or his authorization to navigate one).

## §229 Median-of-3 reps, same build, no code change

`node scripts/verify-warm-instant.mjs --reps 3` (24 warm arms = 8 rows × 3
platforms, 72 samples, plus 3 cold controls), wall time 665 s, 37-45 % CPU:

* **Twitch warm rows, medians of 3**: 541, 556, 580, 655, 684 ms
  (per-rep spread inside one row: 541/556/617 and 541/684/795).
* **Kick cold control**: 497, 867, 529 ms (a COLD row, above the util line).
* **Twitch cold control**: 1 082, 921, 920 ms — under the 3 000 ms product
  budget from cold, and 1.4-1.9× the warm rows.
* `stalls=0` on every warm rep.
* One instrument fault: the YouTube cold control reported
  `first_frame=none / NOT-MEASURED (instrument fault)` on all 3 reps, and the
  gate printed `RED: instrument fault(s) above`. That is the harness failing to
  capture, not the player — recorded as a fault, never as a pass.

Against the owner's stated requirement (**previews under 3 seconds**) every
measured warm and cold row is 3-6× inside it. Against the 400 ms ceiling this
lane set for the warm path, RED — see §228 for where the remaining 400-900 ms
goes.

The gate's own summary line is `RED: 24/24 warm arm(s) missed a budget`, and
per the standing rule that is reported as-is: no arm is claimed as meeting the
400 ms ceiling.

## §229.1 Unresolved: the YouTube cold control produced no frame at all

In the `--reps 3` run, `CONTROL row 9 | youtube | ready=true seconds=6
first_frame=none | stalls=n/a -> NOT-MEASURED (instrument fault)` on **all three
reps**, and the gate printed `RED: instrument fault(s) above`. Two different
things can print that (a harness capture failure, or a cold row that genuinely
never painted), and the `fault()` note that distinguishes them is printed above
the tail this lane captured — so it is **not resolved here**, and it is not
recorded as a pass either. The same control was fine in the single-rep phase run
(§228: `CONTROL row 9 | youtube | ready=true seconds=6 first_frame=519 ms`,
`EXPECTED-FAIL` as designed), which points at something specific to that row in
that run rather than at a standing cold-playback defect. Next lane: re-run with
the fault line captured (`| tee`), then probe that one URL cold if the note says
"no first frame in 20 s".

## §229.2 Why the clip cell is still missing on Kick

`GET /api/channel/clips?kick_slug=<slug>&limit=4&platforms=kick` answers
`clips=[]` for `sorrisolol`, `titiltei` and `nicklink`, with no
`per_platform_errors` — i.e. not an upstream failure, an empty cache. The
running app's settings carry `channel_content_filter: "vods"`, so clips are not
among the rows the channel refresh fetches; that is a user-facing setting, not
this lane's to flip. Consequence: the 12-cell matrix has no Kick clip pin on this
box today. Twitch clip and YouTube Short both resolve (Twitch clip §227,
`youtube /shorts/` 200 in the eight-shape probe).

## §229.3 What the 400 ms ceiling would take next (not attempted)

The warm head for Twitch/Kick is the EXT-X-MAP init plus the first media
**segments** on disk (`vod_head` docstring: "Twitch and Kick VODs are HLS, so the
same 'first seconds play instantly' needs a different unit"). So the player still
pays hls.js's TS demux + MSE append + decoder init for the first frame — that IS
the 250-900 ms in §228, and the 160p warm head proves it is not pixels.

The lever that could move it is to store the warm prefix as **fMP4** and serve it
on the same `stream.mp4` path clips already use, so the element's native demuxer
replaces hls.js's TS parse. That is a design change (a remux step at warm time,
a new serve branch, a Range contract) and it must be measured with
`--reps 5 --phase` before any claim. Not started here: the measured facts that
would justify it are already on the record, the implementation is not a tweak.
