# TC-20261109 — live popup hold freeze at the end of the 15-segment window

Date: 2026-11-09
Channel: YouTube `Mandiocaa` (`MandiocaaYouTube` in the strip)
Instrument: real Chrome (`channel: 'chrome'`), API + built UI on `127.0.0.1:7897`
CPU ceiling: **40 %** on every command below
(`python -m watcher run --cpu 40 --cwd <repo> -- <cmd>`), one heavy run at a time.

## Symptom (before)

```
live#1      1016 ms  MandiocaaYouTube
live#1:hold 20000 ms BROKEN: frozen: clock still for 15 s
             (buffer to n/a max 30.0s at ct 29.9s, ns=2, media requests=22, data in hand)
```

The clock stops exactly at the end of the last playlist body the player parsed
(15 × `#EXTINF:2.0` = 30 s), then hls.js flushes the buffer and the popup
recreates the session.

## 1. Browser instrumentation — what the browser actually did

Probe: `tmp/probe-live-freeze-instr.mjs` (throwaway; console listener,
per-request playlist/segment timeline, hls.js event log, 1 s sampler of
`currentTime` / all `buffered` ranges / levelDetails / latency).

`tmp/freeze-instr-3.log` (the failing shape, verbatim excerpts):

```
@0.8s -> resource?id=75f74ca8ba64c98e            <- the LEVEL (media playlist) id
@0.9s <-200 ct=application/vnd.apple.mpegurl id=75f74ca8ba64c98e head=#EXTM3U ... MEDIA-SEQUENCE:8770
@5.9s <-200 ...                                   MEDIA-SEQUENCE:8772
@7.0s <-404 ct=application/json id=75f74ca8ba64c98e head={"detail":"Unknown preview resource: 75f74ca8ba64c98e"}
@8.0s <-404 ...  @10.0s <-404 ...  @14.0s <-404 ...  (for the rest of the session)

{"n":"hlsLevelLoaded","at":5918}
{"n":"hlsError","at":6918,"err":"networkError/levelLoadError fatal=false",
 "msg":"A network error (status undefined) occurred while loading level: 0 id: 0"}
{"n":"hlsError","at":11542,"err":"mediaError/bufferStalledError fatal=false", ...}
{"n":"hlsError","at":13971,"err":"networkError/levelLoadError fatal=true"}
{"n":"hlsBufferFlushed","at":15570}          <- buffer dropped
{"n":"hlsBufferFlushed","at":15570}
```

and the 1 s sampler:

```
+8.4s  rs:4 ct:31.34 ranges:[[24,34]]  ldet.startSN:8772   <- still playing
+9.4s  rs:4 ct:32.35 ranges:[[24,34]]  ldet.startSN:8772
+10.4s rs:4 ct:33.35 ranges:[[24,38]]  ldet.startSN:8772
+12.5s rs:2 ct:33.94 ranges:[[24,34]]  ldet.startSN:8772   <- level never advances again
+16.5s rs:2 ct:33.94 ranges:[]         ldet.startSN:8772   <- BUFFER GONE, clock frozen
```

`live#1:hold` in the gate reported `ct 29.9`; the probe froze at `ct 33.94` —
same shape: the clock stops at the end of the last playlist body hls.js could
parse, because every reload of that level answered **404**.

`tmp/freeze-instr-1.log` (second, independent capture of the same class): the
level id kept answering 200 with the SAME `MEDIA-SEQUENCE` (8671) for 24 s while
`levelLoadError` fired, then the session was recreated at +28.5 s.

## 2. Root cause — the prewarm's 403 re-resolves and wipes the live resource map

HTTP-only repro: `tmp/repro-live-playlist-404.py` (create the session exactly as
the frontend does, poll `master.m3u8` + the level every 2 s). Before the fix:

```
master 200 bytes=192  #EXT-X-STREAM-INF ... /resource?id=09529b77d90acf04
+ 0.0s master=200 variants=1 level=200 seq=8841
+ 4.7s master=200 variants=1 level=200 seq=8842
+ 6.9s master=200 seq=8844 variants=15 level=404 {"detail":"Unknown preview resource: 09529b77d90acf04"}
+ 8.9s ... level=404 (for the rest of the run, 27/30 polls)
```

In-process repro with a `__setattr__` trace (`tmp/repro-inproc-live-map.py`)
named the writer on the first `custom_master -> None`:

```
!! custom_master cleared by:
  ... _bg_prewarm_live (session.py:1622) -> _prewarm_live_edge (6510)
  -> proxy_segment (hls.py:2125) -> _http_get_bytes (hls.py:811)
  -> _youtube_refresh_and_remap (session.py:2342)
  -> _refresh_youtube_preview_urls (session.py:2453)  session.custom_master = None
```

Chain:

1. `_prewarm_live_edge` (background, off the click path) fetches the live-edge
   segments. One URL is already spent (googlevideo URLs are single-use); it
   answers 403.
2. `_http_get_bytes` treats that as "the player's URL expired" and calls
   `_youtube_refresh_and_remap` → `_refresh_youtube_preview_urls`, which sets
   `custom_master = None`, re-resolves, and ends with
   `_clear_preview_url_caches()` → `resource_map.clear()`.
3. The synthetic master's variant id **is** the level id the browser polls
   (`sha256(entry_url)[:16]`). It is now gone → every
   `GET /api/preview/hls/<sid>/resource?id=<old level id>` answers
   `404 Unknown preview resource`.
4. hls.js never gets another playlist body, so it never learns about new
   fragments: the buffer drains at the end of the 15-segment window, the buffer
   is flushed, the clock freezes, and the popup's fatal handler recreates the
   session. That is the gate's `frozen: clock still for 15 s ... data in hand`.

Two defects, both fixed in this pass:

- **A background warm must not re-resolve the session.** Its contract is
  "best-effort, never fail a create".
- **A real re-resolve must not leave a playing player holding a dead level id.**
  hls.js reloads the media playlist every target duration and never re-reads the
  master, so the id has to stay resolvable across the re-sign.

## 3. Changes

| file:line | change |
|---|---|
| `backend/services/preview/hls.py:706-731` | `_http_get_bytes(..., allow_refresh: bool = True)` + why |
| `backend/services/preview/hls.py:821` | YouTube remap now requires `allow_refresh` |
| `backend/services/preview/hls.py:838-845` | `allow_refresh` carried into the retried fetch |
| `backend/services/preview/hls.py:2027-2043` | `proxy_segment(..., allow_refresh: bool = True)` |
| `backend/services/preview/hls.py:2142-2145` | passed into `_http_get_bytes` |
| `backend/services/preview/session.py:6545,6562` | `_prewarm_live_edge` fetches with `allow_refresh=False` (head + pool) |
| `backend/services/preview/session.py:2382` | refresh captures `_old_player_entry` (the URL the player holds) |
| `backend/services/preview/session.py:2506-2521` | after the refresh/clear, `resource_map[sha256(old_entry)[:16]] = new entry_url` — the level id survives the re-sign |

No `src/` change: hls.js config (`liveSyncDurationCount: 3`,
`liveMaxLatencyDurationCount: 8`, `backBufferLength: 20`, playlist load policy)
was read from the live instance and is not implicated — the level 404s come
before any of it matters. `npx tsc --noEmit` therefore not needed.

## 4. Verification

HTTP repro after the fix (`tmp/repro-live-playlist-404.py`):

```
+ 24.6s master=200 seq=- variants=1 level=200 seq=9060
+ 40.7s master=200 seq=- variants=1 level=200 seq=9068
+ 55.0s master=200 seq=- variants=1 level=200 seq=9074
level failures: 0   (the trailing 3 are "Preview session not found or
                     expired" after an app hot-reload dropped the session)
```

i.e. the master stays the synthetic master (`variants=1`), the level keeps
answering 200 and its `MEDIA-SEQUENCE` keeps advancing for the whole window.

Narrow backend tests (one run):

```
py -3 -m pytest tests/test_seek_reuses_resolve.py tests/test_resource_map_bound.py
      tests/test_preview_stale_resource_id.py -q
16 passed, 1 warning in 53.72s      (exit 0, ceiling 40%)
```

Both findings asserted directly (`tmp/check-live-fix-two-findings.py`, exit 0,
6.7 s, ceiling 40 %; it creates one live session against the real API and
monkeypatches only the upstream response):

```
A ok: background 403 -> StalePreviewUrls without remap; player 403 -> remap
B ok: db749d1ea7a21b3b kept across refresh -> new entry, level reload 200 (9006 bytes)
```

A = `_http_get_bytes(..., allow_refresh=False)` returns 403 → raises
`StalePreviewUrls` and calls `_youtube_refresh_and_remap` **zero** times; the
same call with `allow_refresh=True` calls it exactly once.
B = the real `_refresh_youtube_preview_urls` does re-sign `session.entry_url`,
the id `sha256(old entry)[:16]` the player holds stays in `resource_map` and now
points at the new URL, and `proxy_playlist` on that URL answers 200.

Gate after the fix:

```
VODRIP_UI=http://127.0.0.1:7897/ VODRIP_PIN_LIVE=mandiocaa \
  python -m watcher run --cpu 40 -- node scripts/verify-live-preview-3s.mjs
```

```
  startup    524 ms (DOM 1071 ms), 3 live tile(s)
  live#1     1016 ms  MandiocaaYouTube
  live#1:hold 20000 ms window  MandiocaaYouTube  PLAYED THROUGH
  live#2     870 ms  MandiocaaYouTube
  live:hover 562 ms  MandiocaaYouTube (hover 350 ms)
  vod        2044 ms to playing  row6 (Twitch) ...

limit 3000 ms | attempted 6 | failed 0 | skipped 0 | invalid 0 | restarts-unknown 0 | no-verdict 0
  live#1    1016 ms  supervisor_restarts=0  valid=true  renderer_stall=234ms
  live#1:hold 20000 ms  supervisor_restarts=0  valid=true
measurement class: passed-in-stalled-window (... the budget held, product latency at this load unproven)
```

Exit code `0`.

Before → after on the arm that mattered:

```
live#1      1016 ms  MandiocaaYouTube                         (unchanged)
live#1:hold 20000 ms BROKEN: frozen: clock still for 15 s ...  ->  PLAYED THROUGH
```

Notes:
- `ui at measurement: ui=built 2026-11-09 03:25 STALE by 9s (newest source:
  src\previewPlayerUtils.test.ts)` — the newest source is a **test file**, which
  is not in the bundle; the built UI is current for this (backend-only) change,
  so `build-copy` was not run and the owner's running app was not rebuilt.
- `measurement class: passed-in-stalled-window` — the governor reported a crit
  window (`peak_gap=8675ms`) during the run; the arms still held. Diagnostic,
  not a gate.

[INFERENCE] The spent-URL 403 comes from the same googlevideo single-use
property the code already documents ("a googlevideo URL dies on its second
fetch"); the probe captured the *consequence* (403 → remap → 404 on the level),
not the raw upstream status line of that prewarm segment.

## 5. Instrument files (throwaway, under tmp/)

- `tmp/probe-live-freeze-instr.mjs` + `tmp/freeze-instr-1.log` / `-3.log`
- `tmp/repro-live-playlist-404.py`
- `tmp/repro-inproc-live-map.py` (carries the `custom_master` trace)
- `tmp/check-live-fix-two-findings.py` (A/B assertions above)
- `tmp/gate-live-after-fix.log`
