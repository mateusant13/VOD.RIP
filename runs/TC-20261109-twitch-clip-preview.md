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
