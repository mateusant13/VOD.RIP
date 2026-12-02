# VOD.RIP-remake — Agent Instructions

**Pinned skill version: `project-revival` v4.8.0** (`C:/Users/Administrador/.agents/skills/project-revival/SKILL.md` declares `version: "4.8.0"`, measured 2026-11-30). This repo's rail driver is `py -3 scripts/revival-gate.py` (feature map, angle matrix over `harness/angulos.tsv`, budgets, friction, codeintel balance); `scripts/suite-gate.py` remains the product suite gate.

## CLI / HTTP API — the few commands that matter

`scripts/vodrip-dl.py` is a thin stdlib client for the app's own download API; it does NOT
download anything itself. The app must be running on loopback (`PORT`, default `7897`;
`VODRIP_API` overrides the whole base URL). YouTube extraction needs the cookie bridge
(`GET /api/session/cookies/status`), not CLI credentials — no token/auth is required on any
download route. The script exits `0` on success, `1` when a job waited and failed, `2` on an
API 4xx/5xx, and `3` when the API is unreachable; `--json` prints raw responses.

```bash
py -3 scripts/vodrip-dl.py info "https://www.youtube.com/watch?v=..."   # qualities/sizes
py -3 scripts/vodrip-dl.py dl URL --quality 1080p --transcript --wait
py -3 scripts/vodrip-dl.py dl URL --audio --codec mp3 --output talk.mp3
py -3 scripts/vodrip-dl.py dl URL --from 90 --to 150 --no-transcript     # crop a window
py -3 scripts/vodrip-dl.py live URL --platform twitch --title "stream" --wait
py -3 scripts/vodrip-dl.py list            # queue + recent + completed
py -3 scripts/vodrip-dl.py status <id>     # pause | resume | cancel | remove <id>
```

Formats come from the existing app, not from the CLI: `--quality` accepts `source` (default,
best HLS variant), `best`, `worst`, `NNNp` (e.g. `720p`, height-capped) or any raw yt-dlp
selector; `--audio` selects `bestaudio` and `--codec` picks `copy` (m4a, no re-encode), `aac`,
`opus`, `mp3`, `flac`. Video muxes to mp4; `--transcript`/`--no-transcript` and `--chat` control
the sidecars (the app setting decides when the flag is omitted). URLs containing `/clip/` go to
the clip route; `--wait` polls the SAME job until `Completed`/`Cancelled`/`Failed`, with no
work cap. Payload schema: `backend/models/schemas.py:25-69`; route validation:
`backend/routers/downloads.py:132-175`; format resolution: `backend/services/ytdlp_download.py:946-1102`.

Underlying HTTP API (`http://localhost:7897`):

|Route|What it does|
|---|---|
|`GET /api/info/video?id=<url>`|title/channel/duration/`qualities`/`size_by_quality` before the download|
|`POST /api/download/video`|VOD; JSON `{"url", "quality", "audio_only", "audio_codec", "output_file", "crop_start", "crop_end", "include_transcript", "include_chat", "title", "channel"}` → `{"download_id", "status": "started"}`|
|`POST /api/download/clip`|same body, for clip URLs|
|`POST /api/download/live`|`{"url", "platform": "twitch"|"kick"|"youtube", "title", "channel", "headers"}`|
|`GET /api/download/{id}` · `GET /api/downloads`|one job / queue+recent+history|
|`POST /api/download/{id}/pause|resume|cancel|remove`|job control|
|`GET /api/download/{id}/stream`|SSE progress|
|`GET /api/research/search?q=<q>`|hybrid transcript+chat answer: `channel`, `date_from`, `date_to`, `only_platform`, `limit`, `mode=hybrid|chat_only`|
|`GET /api/research/raw?q=<q>`|independent raw substring scan of `messages`+`transcripts`, no vectors/FTS rank|
|`GET /api/research/eval?q=<q>`|precision/recall of `search` against `raw`, plus missed/tool-only rows|
|`POST /api/research/index`|bounded resumable chat-vector pass (`{"channel","date_from","date_to","budget_s","max_buckets"}`)|
|`GET /api/research/thread?q=<q>`|bounded cross-platform narrative thread: `window_sec`, `max_hops`, `only_platform`, `channel`, `use_vector`, `refresh`; no clips required|
|`GET /api/gallery`|list of stitched gallery entries; `GET /api/gallery/{id}` one entry|
|`GET /api/gallery/{id}/video`|Range-capable video stream for the selected gallery id|
|`POST /api/gallery/stitch`|`{"query","days","platforms","titles","stitch"}` — thread → stitch → hourly chapters; `platforms` must be all three or exactly one; `stitch:false` is the text-only arm|
|`GET /api/gallery/{id}/status`|stitch progress/state for one gallery id|

**YouTube captions on preview videos:** the CC button in the player toggles the SAME caption
overlay used by live transcription (`src/components/CaptionOverlay.tsx`, shared by
`LivePlayerPopup.tsx` and `VideoCaptionOverlay.tsx`; pure timing/reveal rules in
`src/captionCues.ts`). It reads published manual/auto caption tracks through the existing
`GET /api/subtitles?url=…&langs=en,pt,es`
(`backend/routers/subtitles.py:643-683`) — no ASR model, no new endpoint; the button is hidden
when the video has no requested track. Captions are timed against the preview video clock;
drag and font size follow the live overlay's saved preference.

**Research CLI (`scripts/vodrip-research.py`)** answers "what was said in the lives?" from the
archive; the app does not have to be running. `index` builds a bounded, resumable sidecar of
60 s chat vectors (`H:/VOD.RIP-data/research-index.db`, override with `VODRIP_RESEARCH_INDEX_DB`);
`search` ranks chat vectors + transcript vectors + FTS5 + joined events; `raw` re-answers the
same query by direct substring scans of raw rows; `eval` grades `search` against `raw` at 60 s
granularity. It exists because the cursed-knife question lives only in chat: 3 exact FTS rows in
`messages`, 0 in `transcripts` — a transcript-only vector store cannot see the evidence.

```bash
# ALWAYS pin the archive in this checkout: the resolver can drift to the C: orphan.
export VODRIP_ARCHIVE_DB=H:/VOD.RIP-data/archive.db
py -3 scripts/vodrip-research.py index --channel cellbit --since 2026-11-24 --to 2026-11-29 --budget 120
py -3 scripts/vodrip-research.py search "faca amaldiçoada" --channel cellbit --since 2026-11-24 --json
py -3 scripts/vodrip-research.py raw "faca amaldiçoada" --channel cellbit --since 2026-11-24
py -3 scripts/vodrip-research.py eval "faca amaldiçoada" --channel cellbit --since 2026-11-24
```

Every payload names its `archive` file. Exit codes: `0` results, `1` empty, `2` usage,
`3` cannot measure. An unbuilt index degrades to lexical, never an exception. The sidecar is
rebuildable: retire it only when no query is in flight. Heavy runs go through
`scripts/hidden-py.py --cpu 20` with 2 BLAS threads and a declared wall budget.

### Research thread, stitch, gallery, and LFM titles (contract 2026-11-30)

**Thread verb** (`backend/services/research.py::thread`, CLI `scripts/vodrip-research.py`).
The new `thread` verb is an evidence walk, not a summary: FTS5 lexical anchors
(`lexical_hits(q, videos, terms=False)`) expand by ±`EVENT_GAP_SEC` (1800 s) in WALL time
(`started_at(v) + offset_sec`), reading `messages` and `transcripts` from ALL platforms.
Nodes are `(platform, video_id, bucket_sec)` with bounded text and a `chat`/`transcript`/`clip`
source; clips are hints, never a prerequisite. Edges join temporal adjacency (|Δwall| ≤ 300 s),
shared rare tokens (corpus idf), and e5 cosine reusing `archive_embed`. A deterministic beam
search decays `0.85` per hop and stops at `score < 0.05` or `max_hops=12`; no `LIKE '%…%'`.
Caps: 40 videos per window, 200 lines per source/video, 400 nodes total. The sidecar
`H:/VOD.RIP-data/research-index.db` holds `thread_runs` / `thread_nodes`, keyed by
sha256(query + params + model_fp + archive size/mtime). Platform removal must be explicit
and ledgered in `scope.excluded`.

```bash
# Pin the live archive explicitly: the resolver can drift to the C: orphan.
export VODRIP_ARCHIVE_DB=H:/VOD.RIP-data/archive.db
python scripts/vodrip-research.py thread "faca amaldiçoada" --days 7 --json
# exit contract is the same as the other verbs: 0 results, 1 empty, 2 usage, 3 cannot-measure
```

The payload is `{query, threads, events, stats, scope, archive, wall_s}`; each event carries
`{platform, video_id, start_sec, end_sec, wall_ts, source, snippet, score}`. `events` is the
hand-off to stitching — a clip is optional evidence, never a gate.

**Cross-platform VOD twins (default, 2026-11-30).** `backend/services/vod_twins.py` makes the
default path answer from YouTube + Twitch + Kick: when an event is found on one platform, the
same broadcast on the other platforms is injected as a `{"source": "twin", "twin_of": ...}`
event. Matching is deterministic and bounded (≤2000 videos, one twin per other platform): it
uses `canonical_key`/`content_sha256`, the channel family from `chat_embed._channel_key`
(`CellbitLives` and `cellbit` are the same personality), wall-clock overlap and title tokens —
no network, no `LIKE '%…%'`. `search`, `raw`, `eval`, `thread`, `/api/research/*`, `/api/gallery/stitch`
and `stitch_events` all expand by default. The sole admissible filter is explicit:
`--only-platform twitch|kick|youtube` (CLI) or `only_platform` (API). A 2-of-3 `platforms` list
is refused with HTTP 422; it must never silently delete a platform. Every removal is ledgered in
`scope.excluded` / `scope.twin_scope.excluded` and `twins_injected` appears in thread stats and
stitch receipts. In a stitch, a failed or subscriber-only VOD is skipped when a twin segment is
available instead of aborting the whole video.

```bash
py -3 scripts/vodrip-research.py thread "na praça o recibo" --days 7            # all platforms + twins
py -3 scripts/vodrip-research.py thread "faca amaldiçoada" --only-platform twitch  # explicit filter
```


**Stitch** (`backend/services/stitch.py`, CLI `scripts/vodrip-stitch.py`, tests
`backend/tests/test_stitch.py`) turns those events into `[start_sec-pad, end_sec+pad]` segments
(pad 30 s, clamped at 0). Reuse the yt-dlp/HLS/progressive and ffmpeg infrastructure: prefer
byte-range fetches over a full VOD download; otherwise download once, cut locally, and cache
by `(video_id, start, end, quality)`. Concatenation uses the ffmpeg concat demuxer with
`-c copy` when codecs match, else an explicit re-encode honestly recorded in the receipt.
Chapters are 1 h of the STITCHED video (not wall time), each
`{hour, start_sec, end_sec, title, thumbnail, events}`. Output:
`H:/VOD.RIP-data/gallery/<id>/{video.mp4,chapters.json,thumbs/*.jpg}`.

```bash
python scripts/vodrip-stitch.py --help   # flags belong to the stitch lane; do not guess them
python -m pytest backend/tests/test_stitch.py -q
```

**LFM 2.5 mini titles** (`backend/services/hour_titles.py`, downloader
`scripts/fetch-lfm25-mini.py`, tests `backend/tests/test_hour_titles.py`). Fetch the GGUF with
verified sha256 into `H:/VOD.RIP-models/lfm25-mini` (llama.cpp when available, else
transformers with a thread cap); never into C:. Title i comes from hour i events plus titles
1..i-1 at temperature 0 / fixed seed, ≤90 chars, descriptive and narratively continuous.
An absent model is a typed CANNOT-MEASURE, never an invented title.

```bash
python scripts/fetch-lfm25-mini.py        # sha256-verified model bootstrap
python -m pytest backend/tests/test_hour_titles.py -q
```

**Gallery API + UI.** Router `backend/routers/gallery.py` owns the five routes in the table
above; `/video` is Range-capable and `stitch=false` on `/stitch` is the text-only arm. The UI
(`src/components/GalleryView.tsx` plus styles) puts stitched videos on the left and the
selected video's hour-by-hour chapters with thumbnail and title on the right; the form carries
the explicit opt-in "costurar vídeo" vs "só texto".

```bash
curl -s 'http://localhost:7897/api/gallery'
curl -s 'http://localhost:7897/api/gallery/<id>/status'
curl -s -H 'Range: bytes=0-' 'http://localhost:7897/api/gallery/<id>/video' -o part.mp4
curl -s -X POST 'http://localhost:7897/api/gallery/stitch' -H 'Content-Type: application/json' \
  -d '{"query":"faca amaldiçoada","days":7,"platforms":["youtube","twitch","kick"],"titles":true,"stitch":true}' | python -m json.tool
```

Gallery bytes are the external `research-gallery` artifact family in `.artifacts.toml`:
regenerate with the CLI, never delete a live gallery id without explicit opt-in. LFM weights
live under the existing `model-weights` family at `H:/VOD.RIP-models/lfm25-mini`. Every heavy
step above is backgrounded: 1 worker, 2 BLAS threads, 20 % CPU, VeryLow IO, bounded wall,
through `scripts/hidden-py.py --cpu 20`.


## Owner order 2026-11-12 — everything from VOD.RIP launches in the BACKGROUND

Verbatim: *"chega de me atrapalhar. abre qualquer coisa do vodrip em background a partir de agora"*.

- Every command, probe, gate, browser run and build this project starts runs **backgrounded**: no
  tab that takes focus in his Chrome, no console window, no foreground process. `bash` jobs that
  outlive a few seconds go `async`/background; Python probes go through `scripts/hidden-py.py` (which
  already applies `CREATE_NO_WINDOW`); a browser run opens its tab with `background: true` and closes
  only that tab.
- This supersedes any earlier instruction to drive HIS Chrome tab for a measurement: the relay is
  still allowed, but the tab must not steal focus and must not be his active one.
- A run that cannot be backgrounded is not run; report `CANNOT-MEASURE: needs a foreground window`
  instead of opening one on his desktop.

## Assume this box is 10× weaker than it looks: declare the ceiling BEFORE the heavy step (owner order 2026-11-24)

Owner, verbatim: *"meu pc ja ta dando stutter nessa porra"*, followed by the order to assume a 10x weaker
machine and to write the code that way. Measured on this box in the six hours before the order
(`G:/watcher-state/status/events.jsonl`, 3 445 records, `perf_verdict` rules):

- `stutter.machine` 22×, `stall.window` 22× with `total_ms=119 252` and `peak_gap_ms=32 628` while
  `peak_disk_ms=0.03` — the stalls were **scheduler + DPC + process creation**, not disk latency.
- `disk.saturated` 20× on volume **I**:, `queue_avg=2.44` (threshold 2) — I: is the bottleneck volume.
- `creation.storm` from `msedge.exe` **170 creations/s**, `omp.exe` **6-7/s**, `pythonw.exe` 6-13/s — a
  fan-out of short-lived children is itself the stutter, even when each child is cheap.

Rules that follow, and that outrank any "fast enough" judgement:

1. **Declare the budget before the work**: CPU (% of one core), threads, private commit (GiB), I/O (MB/s),
   worker count, and the time window, printed in the command or its receipt. A limit never measured is not
   a limit; a ceiling raised to hide a defect is the defect.
2. **One heavy step at a time.** Never two probes, builds, model loads, or fan-outs concurrently. Queue
   behind the owner's game/stream; do not cancel declared work because he is playing.
3. **Prefer doing less over doing it faster**: drop duplicate work, batch, cache by the content of every
   answer-changing input, resume incrementally, reuse one process instead of spawning per item. A cap comes
   only after the work itself got cheaper.
4. **No unbounded loop, fan-out, or in-memory accumulation.** Every walk has a row/byte ceiling and a refusal
   path (`_SPAN_MAX_POOL` and `_CHAT_DEDUPE_WINDOW_MAX_ROWS` in
   `backend/services/archive_db.py` are the models).
5. **Batch tool calls and children.** K spawns of a one-shot process is a creation storm by construction;
   loop inside one process, or ask the index once.
6. **Never move stored data off I:** — the I: cost is reads/writes, so delete, batch, cache or make the I/O
   async. Relocating a store is forbidden even when it looks like the fix. **SUPERSEDED for the live DB only (2026-11-30):** the live store is `H:\VOD.RIP-data\archive.db`, picked by `fastest_disk()` (`backend/services/disk_hygiene.py:501-504`, `backend/services/disk_detect.py:133`); `backend/services/archive_db.py:450,936` moves the DB via `_migrate_db_to_data_dir()`. Generated work still stays off C:; this exception covers the live DB only.
7. **Rerunning unchanged work is prohibited**: a retry replays the first attempt's completed steps, and a tool
   that recomputes from zero after an unrelated edit is defective, not slow.
8. **A measurement is a heavy step too, on the measuring side.** Measured 2026-11-27: an 8-rail
   `revival_verify.py` ran in one window with a surface measurement, so the latency rows refused at "box at
   71% CPU (ceiling 25%)" and two DMs arrived about a tree that was mostly waiting behind my own job. A
   surface or latency reading is taken with NO rail, gate or build running, and the receipt names the jobs
   that were live at the read instant.
9. **Restart-to-apply is declared, counted and bounded: one boot per landed fix.** 2026-11-27 the same tree
   was relaunched at 08:38Z and 08:57Z (a bound, then its release), and the census counted every `run.py`
   boot from this cwd as a "run in 60 min". State the reason (`POST /api/exit` to apply <sha>) and the boot
   count in the receipt; never relaunch to see whether something changed.
10. **A per-item platform fetch in a loop is a batch, not a loop.** `services/archive_watchdog.py:295/360`
   issues one live-status fetch per saved channel (`MAX_LOOKUPS_IN_FLIGHT=2`, `POLL_INTERVAL_SEC=60`), and
   with 66 channels the measured passes were 38.9-112.9 s (one 388.6) — the loop was continuous, ~66
   fetches/min. Twitch `streams?user_login=` takes 100 logins per request: the ceiling is one request per
   platform per pass, and a new per-item fetch needs that batch checked before it lands.
11. **A count names its population; a commit's numstat comes from `git show --stat`.** Measured
    2026-11-27: `codeintel gate --base f79f5b0b` reported "28 changed, 241 line(s)" for a commit whose
    `git show --numstat` is 27 files / +154 / -9. The gate grades the base diff PLUS the working tree, so
    a foreign dirty file (`tools/smoke_paired.py`, 78 lines) was inside the count, and the same command
    re-run minutes later said 51 files because other lanes keep writing. Quote commit size from git and
    gate size as "what the gate graded at <instant>", never as the commit's diff.
12. **A line number comes from `grep -n` on the symbol, never from a `sed -n` window read by eye.**
    Same day, the same receipt cited `POLL_INTERVAL_SEC` at :36 (true :39) and `MAX_LOOKUPS_IN_FLIGHT`
    at :105 (true :98; :105 is `def max_lookups_in_flight()`). A reviewer's diff of 3 and 7 lines is a
    citation defect, and it makes every number beside it suspect.

## Private commit above 6.0 GiB is a card, and the lever is cooperative release (owner order 2026-11-24)

Governor order: *any process above 6.0 GiB PRIVATE commit gets a COMMIT CEILING card.* The number is
`psutil memory_info().private` (PrivateUsage), never RSS; `watcher/sampler.py` records it as `commit_b`
and `commit_forecast.py` already calls a holder "idle" at `private >= 0.5 GiB` with `rss/private < 0.20`.
That is the shape of this project's own risk: a transcribe pass that loads torch + panns + parakeet, a
warm embed ONNX session, and an 18 GB mmapped archive can all reserve far more than they touch.

- **NO kill, NO suspend, NO JOB_OBJECT cap for this — the levers are cooperative**: `Bun.gc`/`gc.collect`,
  drop rebuildable caches, `PRAGMA wal_checkpoint(TRUNCATE)` on an idle archive connection, close idle
  preview sessions and model sessions, release buffers after a batch instead of holding them for the next.
- **An app process over 6 GiB is a defect in what it retains**, not a reason to cap it: bound the batch size,
  stream instead of accumulating, and let the OS reclaim pages by actually freeing them.
- The harness side already answers release requests from `G:/Temp/omp-release` (perma extension); a lane that
  wants its own footprint down asks there instead of restarting anything.

## A scratch ASR script that imports numpy first is a 3 GB reservation (measured 2026-11-20)

The watcher filed `dm-1f4287993cab1cb78073`: `python.exe(36980)` — a THROWAWAY probe at
`tmp/alanzoka-clip/run_asr.py`, not the app — held **3.08 GB private against 1.31 GB resident for 133 s with
zero CPU progress, at 98.5 % commit charge**, and the owner was in a game (`deadlock.exe`) at the time.

- **The cause is import order, and it is the same one this file already names for
  `--once`.** `archive_transcribe` sets the five BLAS/OpenMP vars at module import (line ~108); the probe
  imported `numpy` in the FIRST statement, before that module, so OpenBLAS sized a per-thread arena for
  all 20 logical cores and never touched it. `backend/run.py`, `worker_server._child_env()`, `conftest.py`
  and `scripts/hidden-py.py` all pin the env — a hand-written `tmp/*.py` does not, and its parent's env
  protects nothing.
- **A measurement script is heavy work even when it is 40 lines.** It loads parakeet/onnxruntime; it goes
  through `pythonw.exe scripts/hidden-py.py --cpu 40 <script.py>` like any other probe, and its first
  import must be the capped module (or `import os` + the five `setdefault` lines) — never numpy.
- **A retry loop around a heavy child is a spawn storm.** The first kill was replaced by a second
  invocation 3 minutes later; killing the supervisor (`py -3 …`, pid 52040) and its child (51188) together
  is what stopped it. Identity (pid + creation time + argv) is re-read immediately before every kill.
- **The queue stands down while the owner plays.** With `deadlock.exe` up and commit at 99.4 %, the 40-min
  ASR run is deferred, not squeezed in; the transcribe lane keeps its ceiling (one process, 2 BLAS threads,
  `--cpu 40`) for when the machine is quiet.

## Numeric worker: 2 threads is not a GB ceiling (measured 2026-11-28)

- Bare `import numpy`: **631 MB private commit / 34 MB RSS** unpinned; **53 MB private / 34 MB RSS** with all five BLAS/OMP/MKL/NUMEXPR/VECLIB vars at `2` — 578 MB reserved but never touched.
- `worker_server._child_env()` assigns those five to `2` for every worker child; `scripts/suite-gate.py` only cages CPU and `backend/conftest.py` pins four vars with `setdefault` — a hand-written probe inherits none of it.
- **A numeric worker is thread-bounded, NOT GB-bounded**: declare private commit (GiB) beside threads, measured BEFORE the job starts; residual arena is debt, not speed. The 10x-weaker rules above still govern: one heavy job at a time, ceiling in threads/MB/s/GiB, cache + resume by every answer-changing input, no unbounded loop/fan-out/in-memory accumulation, and a cap only after the work itself got cheaper.

## A ceiling only holds on a CURRENT generation: the supervisor is the spec (measured 2026-11-26)

The watcher filed a commit-pressure card on `python.exe(87596)` — 1.55 GiB private against 0.07 GiB resident.
Re-measured here: **4 992.9 MiB private / 92.1 MiB resident / peak ws 1 106.1 MiB / 21 threads**, drift
**0.0 MiB per 60 s** (a reservation, not a leak), owning a live `transcribe-kick-92bab897` at progress 0.872.

- **The child was correct for the code that spawned it.** `worker_server.py` had already landed the
  arena pin, but that supervisor's own process (uptime 12 029 s) predated it, and the supervisor is what
  builds the child's env. `setdefault` made the pin advisory anyway: an inherited `OMP_NUM_THREADS=20`
  wins. 21 threads = one untouched arena per logical core.
- **Nothing restarts a healthy supervisor**, so a spawn-contract fix is unreachable for the life of the
  generation — that, not the 4.9 GiB, is the defect. `_child_env` now **assigns** the five arena vars, and
  `_newer_code` + `_supersede_self` make a generation older than `worker_server.py`/`asr_worker.py`/
  `services/archive_transcribe.py` `os.execv` itself at the first clean child exit (the only boundary where
  the row is committed or released). `os.execv`, not "exit and let the app respawn": this supervisor's own
  parent was already gone and the app boots a worker only on a takeover tick.
- **Never kill live work to collect a card.** The replacement happened by itself at the job boundary —
  the transcribe row reached `done`/1.0 and the supervisor spawned a new child. Measured after:
  **1 403.2 MiB peak private (1 378.6-1 383.2 current), ws 166-198 MiB, peak ws 809.7 MiB, drift -4.5 MiB
  / 40 s**, 2 045 jobs done and the last one finished at 1.0 progress. **4 876 -> 1 370 MiB, -72 %.**
- **The pin bounds COMMIT, not the thread count.** The new child still opens 28-32 threads (torch/ORT
  pools); what collapsed by 3.5 GiB is the reserved arena. A ceiling written in threads would have missed
  the defect; write it in GiB private (peak_pagefile, not just current).
- **Re-read the pid before acting on any card**: `87596` was recycled to `chrome.exe` within the hour. A
  card's pid is a snapshot; identity is pid + creation time + argv, re-read immediately before any action.
- **A foreign daemon can own this tree's worker slot.** `BACKGROUND_SERVER_MUTEX` here was held by
  `I:\vod-rip-wt\wip\mla-settingsloop\backend\background_server.py` (pid 79216), so this tree's API skipped
  its own daemon and that foreign tick's `_maybe_spawn_worker()` would boot `worker_server.py` from *that*
  worktree against the same archive DB. Name it, do not act on another worktree's daemon.

## A length probe that decodes every byte is the stutter, and it ran once per part (measured 2026-11-26)

The watcher filed a stutter card on **`ffmpeg.exe(20244)`**, argv `-nostdin -v quiet -threads 1 -i
G:\Temp\vodrip-transcribe-twitch-2936298211\part-0001.flac -f null - -progress pipe:1`, chain
`ffmpeg(20244) <- python(27720) <- python(89956 = worker_server.py)`. The card's own signals were
`tick-gap, not-scheduled` — its rate read a queue position — so this lane re-measured the pid directly:
**100.2 % of one core, 9.28 s attributed over a 9.44 s window, 24 OS threads**, against a box at 56.8 %
CPU with `I:` at 93.1 % busy / 8.29 ms. A real one-core consumer, not a census artefact.

- **Named cost site**: `_flac_seconds_probe` (`backend/services/archive_transcribe.py:6942-6945`) decodes
  a whole part to the null muxer only to read `out_time_us=`. Its own docstring records 476.9 MB /
  11.45 s / 41.6 MB/s for one 476.9 MB part. `-threads 1` bounds the decoder threads, not the pause.
- **It ran once per part on every resume**: `_fetch_resume_offset` probes every part in the set, so a
  40-part VOD re-read ~19 GB and burned ~8 minutes of one core before the first resumed byte landed.
- **The reducers, in the order the ladder demands** (do less -> do it once -> cache): a part a muxer
  exited on answers from its header (`_clean_part_seconds`: 0.16 s vs 11.45 s, same number); only a
  KILLED part's header over-reports, and the tail-only resume rule means only the last part can be that
  one; the sidecar cache keyed on `(st_size, st_mtime_ns)` makes a repeat probe a hit.
- **A `watcher run --cpu N` cap on that decode would have been the worst lever**: the decode is needed
  once for the tail, and the fix removes it for every other part instead of making all of them slower.

## Ten lanes' checks at once is the freeze, not any single check (measured 2026-11-26)

The watcher filed a stutter card on **`node.exe(42752)`, argv `node …/typescript/bin/tsc --noEmit`,
cwd `C:\Users\Administrador\.omp\wt\ta417b3812\m`** — one lane's type check — and its own evidence
was `tick-gap, not-scheduled`: the governor never got a tick, so the number was a queue position, not
a rate. `watcher perf` in the same hour: **5.3 s and 3.3 s tick stalls**, top actors `System`,
`python.exe(64844)` (the API), `explorer.exe`, `omp.exe(25784)` and two `rustc.exe` builds from a
foreign project.

- **The defect is the concurrency.** Thirteen lanes of one fleet, each running `tsc`/`vitest`/`pytest`
  in its own worktree, plus the archive worker, plus a foreign Rust build — every individual check is
  cheap and the sum froze the box. The card could not name a rate because there was no single culprit
  to name: that is what a fan-out looks like from the governor's side.
- **`node scripts/heavy-lock.mjs [--timeout SEC] -- <command>` is the mechanism.** It takes an
  exclusive lock (`mkdir` on `%TEMP%/vodrip-heavy-check.lock`, shared by every worktree), prints
  `queued behind pid N`, waits with a 500 ms poll and a typed refusal at the timeout (exit 3, nothing
  ran), breaks a lock whose holder is dead after 30 s, and passes the child's exit code through.
  Measured: two concurrent runs → the second printed `queued behind pid 52304 …` and executed only
  after the first released (`released after 3.1s`), `exit 7` passed through as `rc=7`, and a ghost
  lock (pid 999999, 60 s old) was broken with a named line before the child ran.
- **Lanes run ONE narrow test file, never `tsc` and never a suite**; the seat runs the type check and
  the batch once at merge. A lane's report names the `heavy-lock: queued behind pid N` line as the
  proof it waited its turn.
- **A pid in a card is a snapshot**: `42752` had already exited when the card was read (its `vitest`
  sibling `53512` was the live one). Attribute by the worktree under `%USERPROFILE%\.omp\wt\`, then
  by the surviving process — never by the deceased pid alone.
- **The seat is not exempt, and a chained batch is one heavy check.** Second card, same hour,
  `node.exe(24896)` = the seat's own `npx tsc --noEmit`, launched as `npx tsc --noEmit; node …vitest`
  in ONE job that never took the lock. Measured with `python -m watcher profile 24896`: **41.4 % of one
  core = 2.1 % of the machine**, 9 threads, 3.39 s CPU over 8.26 s — while `watcher perf` in the same
  window showed `omp.exe(25784)` tick stalls of **11 456 / 9 018 / 8 612 / 3 910 ms** and
  `ffmpeg.exe(85448)` 3 910 ms. A 2 %-of-machine process cannot hold the governor for 11 s, so the
  card's ranking was again a queue position — but the launch was still wrong: **`tsc`, `vitest`, `pytest`
  and a build all go through `heavy-lock.mjs`, including the seat's merge batch, and a chained
  `a; b` is ONE lock acquisition around the chain, not two unprotected runs.**

### A lane's own surface needs its own PORT **and** its own data dir (measured 2026-11-27)

Two failures in one hour, both from a lane that wanted to measure a preview:

- **The port flag never reached the child.** `scripts/serve-built.mjs --port 7961` passed `7961` to its
  readiness probe and nothing to `backend/run.py`, which binds `int(os.environ.get("PORT", "7897"))`.
  The lane's child bound the owner's `:7897` and his tab was served by a worktree's backend for minutes.
  Fixed: `PORT` rides in the child env, and `backend/tests/test_serve_built_port.py` runs the real
  supervisor against a stub `run.py` and requires the requested port to answer (`6f86eb77`).
- **A separate port is not isolation.** Ten minutes later the same lane bound `:7961` correctly and the
  owner's app still could not start: both resolved the same `data_dir()` (`services/disk_hygiene.py`:
  `VODRIP_DATA_DIR` -> `settings.data_dir` -> fastest drive), so the lane took the `api.pid`
  single-instance claim and his child exited 75 five times into `REFUSED: 5 restarts inside 10 min`.
  Fixed: `serve-built` refuses a non-default `--port` unless `VODRIP_DATA_DIR` is set (`f63d3166`).

**A lane that wants a surface exports all four and proves them before measuring:**

```
VODRIP_DATA_DIR=<worktree>/tmp/lane-data
VODRIP_ARCHIVE_DB=<worktree>/tmp/lane-data/archive.db
VODRIP_COOKIE_DB=<worktree>/tmp/lane-data/cookies.db
PORT=<free port, never 7897>
```

- Prove it with three readings, not with the env you hoped for: the listener pid on your port is YOUR
  child, `GET :<port>/api/health` answers, and the owner's `backend/logs/api-seat.log` gains **no** new
  line during your start. A lane writing into that log is the tell that it took the shared claim.
- `:7897` is the owner's surface and stays exempt from the data-dir guard, because his app must start
  with no override. If your measurement needs his archive, COPY the DB into your scratch dir; never point
  at `H:\VOD.RIP-data` and never restart his process.

## A ceiling is declared before the job and measured after it, never "we will be careful"

Assume this box is **10x weaker than it looks**: it runs the owner's game, browser, messenger and this
fleet at once, and measured 2026-11-26 at 62-92 % CPU and 82-90 % physical RAM while an archive
transcribe child held a **23.7 GB private commit** against a declared 2 600 MB.

- **Declare, in the command's own receipt, before launching**: CPU (% of one core or threads),
  private commit (MiB), I/O (MB/s), worker count, and the time window. A limit nobody measured is not a
  limit — quote the reading or say `UNMEASURED`.
- **One heavy workload at a time**, fleet-wide; `scripts/heavy-lock.mjs` is the mechanism and
  `I:/!watcher/tools/traffic-wait.py --group heavy` is the governor's admission queue.
- **Throttling is the LAST move, never the first.** Every preferable approach is a real optimization:
  do less work, do it once, batch it, reuse it, cache it, resume it, make it incremental, drop the
  duplicate. A cap only comes after the work itself got cheaper (`node scripts/heavy-lock.mjs` vs
  `--jobs 1`; `scripts/measure-boot-io.py --existing-ceiling` vs a read-rate cap).
- **No unbounded loop, fan-out or in-memory accumulation ships**: a scan carries a per-pass budget plus
  resumable state and a typed `CANNOT-MEASURE` when it runs out, never a silently truncated walk that
  reads as clean. A collection that exists only to be counted is a streaming fold.
- **Never re-run unchanged work.** Cache keyed by the content of every answer-changing input, resume
  incrementally, and name the cache hit/miss in the receipt.
- **A store declares four facts or it is a defect**: root, producer, byte cap, retention rule. Measured
  today in this tree: `tmp/` sat 15 MB from a 600 MB cap with a "manual" retention nobody ran, and
  `backend/logs/api-seat.log` grew with no rotation at all while every sibling log rolls.

## A search names the directory that holds the answer, never a shared scratch root (measured 2026-11-26)

The watcher filed a stutter card on **`rg.exe(5456)`, cpu 422.6 % of one core**, argv
`rg -l --no-messages serve-built I:/!watcher/state G:/Temp` — and it was this lane's own eval kernel
that launched it. The question was "which receipts mention `serve-built`"; the answer lived in **one**
directory (`I:/!watcher/state/herdr-inbox`), and the scan swept two shared scratch roots instead.

- **The card's number is a spike, the invariant is the argv.** Re-profiled while it was still running:
  `watcher profile 5456` → **16.5 % of one core, 13 threads, 1.5 s attributed of 9.16 s**. Both readings
  are true; only a thread-capped, single-directory scan is defensible at either number.
- **`rg` defaults to every core and has no ceiling in its own argv.** `IsProcessInJob` said pid 5456 was in
  **no Job Object**, so the governor could not demote the one thing that was the pressure; the fix belongs
  in the invocation, not in the governor.
- **An orphan outlives the probe that launched it.** The eval kernel died (exit 130) and the `rg` kept
  scanning for another 54 s with nothing able to cancel it. Re-read the pid and creation time before acting
  (`5456` was still the same `rg -l …`), then end the surplus — never leave a scan running behind a dead
  parent.
- **`py -3 scripts/scan.py <pattern> <root>…` is the entry point.** It refuses a shared root
  (`G:/Temp`, `I:/!watcher/state`, `H:/VOD.RIP-data`) unless the path is a specific directory under it or
  `--allow-shared` names the intent, walks with `--max-files` (default 4 000) and `--max-bytes`, runs
  `rg -j 2`, and **exits 3 `CANNOT-MEASURE` when the walk hits the budget** instead of silently truncating.
  Measured: the offending argv → **rc 2 in 0.1 s** (refusal, with the episode's DM id in the message);
  the scoped root → 4 000 files / 27 MB in 5.1 s, then an honest rc 3 because that directory itself holds
  more than the budget — narrow the root, do not raise the budget.
- **In the SAME window the dominant pressure was not the `rg`**: `watcher perf` reported 12 stall windows
  in 600 s (35 470 ms lost, worst gap **27 941 ms**) with `verdict=memory-page-in, pfault_rate=154 626/s,
  top=omp.exe(25784) private 6 543.7 MiB`. Attribute the biggest one, and say which one you can act on.

## A probe of `archive.db` is a 14.4 GB read: cage it and ask the index (measured 2026-11-15)

Verbatim owner order that day, same class as the freeze rule: a stutter DM charged `python.exe(43932)`
— argv `backend/worker_server.py`, the app itself — with **io 188 MB/s at 162.7 ops/s, 1156 KB/op**.
Attributed by argv AND cwd, not by `cwd` alone; the same tree measured **0.08 MB/s** minutes later, so
the number was a spike, and the two CURRENT top producers belonged to a peer lane (`H:\sotto`).

- **The file that produces that shape is `H:\VOD.RIP-data\archive.db` — 14.4 GB, 8 270 336 transcript
  rows, 33 tables.** Any read of it is a disk event on the owner's box. `LIKE '%…%'` costs a measured
  **163 067 ms** on one token; `transcripts_fts MATCH` answers the same candidates in **5-37 ms**.
- **Every one-off probe of it goes through the cage**: `python -m watcher run --cpu 40 --io very-low -- …`
  (module root `I:\!watcher` on `PYTHONPATH`). The app's own boot scan is already gated by the
  `PRAGMA user_version` ledger (`archive_db.py:1415-1417`), so it pays once per boot, never per request —
  an ad-hoc probe has no such gate and is the defect.
- **A search pass whose cost grows with the CORPUS, not the query, gets a pool ceiling, not a bigger
  timeout.** Measured on `_phrase_span_rows`: 54 348 candidate rows cost 210 ms and produced hits;
  196 822 rows cost **8.47 s tottime / 71.8 s cumulative and produced ZERO hits**. `_SPAN_MAX_POOL = 40000`
  now refuses the unpayable pool in one COUNT probe (~37 ms) and the pinned test
  `backend/tests/test_span_pass_pool_gate.py` holds both arms.

## Owner rule — ship work without paperwork drag (2026-10-31T02:59:01-03:00)
Keep useful behavior and its minimum proof/docs moving in the same fast delivery. Skip optional process artifacts when they cost more than the change. Before agent fan-out or disk-heavy builds/tests, use `fast-land-shared-artifacts`: measure total disk growth, share the sanctioned target/cache across lanes, and serialize instead of duplicating heavy artifacts when sharing is unsafe. This owner direction supersedes older process checklists that add optional work without protecting a concrete risk; keep only minimum proof for correctness, security, data integrity, or destructive work.

## Owner rules from retro 2026-11-08 — where a "fixed" claim and a cap may and may not come from
Four rules, each with the owner's own dated words behind it. They exist because he had to repeat himself.

**1. A latency/playback "fixed" comes from HIS surface, never from a gate.** Verbatim: *"eu vou testar algo
que voce diz que ta funcionando"* (2026-10-27T22:13), *"EU ACABEI DE ATUALIZAR O LOCALHOST (F5), FUI NUM
CANAL, CLIQUEI NO PREVIEW, E ESSA PORRA TA CARREGANDO POR MUITOS SEGUNDOS"* (2026-11-08T05:59), *"É PRA TU
FECHAR OQ TU NAO CONSEGUI"* (2026-11-08T06:33). The gates measure the DEV server on :5173 (StrictMode pays
~0.35-0.5 s of StrictMode double-attach) and any browser arm measured while a lane edits `backend/` or
`src/` is contaminated by the dev reloader — measured: all endpoints 500 for ~10 s, which no player bug
produces. So a claim carries the SURFACE it came from: `dev-gate`, `packaged-app`, or `owner-CDP`.

**Which surface is "his" is a measured fact, not a preference.** He refreshes localhost on :5173 (`"EU
ACABEI DE ATUALIZAR O LOCALHOST (F5)"`) AND opens the desktop app (`"TU VAI ABRIR O VODRIP NA MINHA FRENTE,
O APP DESKTOP DELE"`) — so the DEV server is a legitimate target that MUST meet the budget WITH the
StrictMode tax, not be excused by it. The rule is therefore: name the surface, and when the claim is about
what HE sees, measure the surface he actually uses, with no lane editing `backend/` or `src/` inside the
window. `backend/static/index.html` + `dist/` exist (built 2026-11-08T07:20) and are stale relative to
`src/` — a packaged-app arm needs `npm run build-copy` first, and the receipt says which build it measured.

**2. Two kinds of cap, and only one of them is allowed.** Verbatim: *"cap? tira todos os caps. pare de ser
imbecil. nao e assim que se faz engenharia de software"* (2026-11-08T05:03). A **work cap** — a retry limit,
a reload limit, a "give up after N seconds" — that abandons the owner's job is FORBIDDEN: it converts a
product defect into a quiet refusal. A **machine-cost ceiling** — `watcher run --cpu 40`, a 4 MiB/s download
bucket, `OMP_NUM_THREADS`, `--jobs` — is REQUIRED for heavy work, stated as a number, and must never be what
decides the product's behaviour. Never trade one for the other.

**Where the machine-cost ceiling now LIVES (2026-11-08).** It is code, not a rule to remember:
`backend/conftest.py` cages every pytest run at import (thread caps, IDLE while `GetLastInputInfo` says the
owner is at the keyboard, BELOW_NORMAL when idle, EcoQoS), `backend/pytest.ini` gives every test a 180 s
wall clock, and since 2026-11-12 the same `conftest.py` arms a **process-level** wall clock
(`VODRIP_PYTEST_MAX_WALL_S`, default 900 s, `os._exit(3)` with every thread's stack dumped) because the
per-test clock does not cover collection, an import, or a session fixture — measured: `pytest
tests/test_transcribe_shards.py -m real` parked 601 s holding 1.61 GB of private commit at 81 % charge with
zero CPU progress, and the per-test thread clock cannot interrupt that shape at all; `backend/services/hidden_spawn.py` puts `JobObjectCpuRateControlInformation`
(`ENABLE│HARD_CAP`, `VODRIP_BG_CPU_PERCENT`, default 40 % of the machine) on the job that carries EVERY child
this tree spawns. Do not add another ceiling beside these two — a third one is a rule that will be forgotten,
which is exactly what produced 62 stutter DMs. When a heavy job is launched by hand, still go through
`py -3 -m watcher run --cpu 40 --` (I:/!watcher): the in-process cage cannot see a process it did not start.
**Interpreter layout moved to H: (2026-11-15, w12:pG DM `dm-31452e2960cfe74fcfb0`).** Python 3.11 now
lives at `H:\Python311`; `C:\Program Files\Python311` is a **directory junction** to it, so every
absolute path written above still resolves (`py -3` reports `C:\Program Files\Python311\python.exe`,
3.11.8). The rule that follows: **never install anything into `C:\Program Files\Python311`** — it is a
pointer, and the owner wants installs on H. Use `H:\Python311` or a project venv. CUDA toolkit 13.5 is
at `H:\CUDA\v13.5` with `CUDA_PATH` pointing there and `C:\Program Files\NVIDIA GPU Computing
Toolkit\CUDA\v13.5` a junction beside it; `torch` stays 2.7.0+cu128 and still sees the RTX 5080.

The one command for that is `"C:\Program Files\Python311\pythonw.exe" scripts/hidden-py.py --cpu 40 -m pytest
<target>` (or `<script.py> [args]`): it adds the console suppression the bare `watcher run` does not, pins the
BLAS thread env, and re-emits the child's output — measured 2026-11-09, `--cpu 10` returned the child's own
exit code with `OMP_NUM_THREADS=1`. `scripts/hidden-node.py` is the node twin; a probe that bypasses either one
is the rule being broken, not a shortcut.

**THE BUNDLE IS A HEAVY JOB TOO, and this lane proved it the expensive way (2026-11-11).** Two
STUTTER DMs landed inside one pass naming `worker_server.py` at 8.4 % and 11.4 % of the machine. The
re-profile right after each episode was **0.0-0.1 %** (0.06-0.11 s of CPU per 8 s window) — the
back-end was innocent between bursts; the burst was the pass itself, and the heaviest thing a pass
runs is the Vite/esbuild bundle (one worker per core for ~16 s). So:

    py -3 scripts/build-capped.py           # the only way a pass rebuilds: 40 % ceiling, artifact asserted
    py -3 scripts/build-capped.py --plain   # only with the reason written next to it

Measured the same day, same box: plain `npm run build-copy` **16.3 s** of all-core fan-out; through
`scripts/build-capped.py` **9.95 s / 15.5 s** with `dist` rewritten and exit 0 — the ceiling costs
nothing because the uncapped run was waiting on the machine it was choking. One rebuild per pass, never
beside a live-preview arm run, and the build goes through `scripts/hidden-py.py` (the project's own
console-suppressing ceiling) rather than a second cap invented here.

**`watcher run -- py -3 …` IS NOT THE WRAPPER, and this lane got it wrong 20 times in one session
(retro 2026-11-11).** The watcher's Job Object bounds CPU and NOTHING ELSE: a `python -c` probe launched through it
inherits the parent's whole environment, so OpenBLAS sizes its arena for every logical core. Measured that day:
one such probe's child reserved 10.10 GB of private commit with 0.15 GB resident, and it was still parked when the
watcher filed a commit-pressure DM naming it. The wrapper that pins the BLAS env is
`scripts/hidden-py.py --cpu N <script.py>` (or `--cpu N -m pytest <target>`); `watcher run` is only the CPU cage
AROUND it. Write the probes this session spawns with the wrapper, not with a bare `python`.

**A LAUNCH PATH THAT SKIPS THE LAUNCHER IS A 10 GB RESERVATION (measured 2026-11-11).** Every heavy child in
this tree must cap ITSELF at import, because the parent's env protects only the parent's own spawns. Measured
on this box: `python -m services.archive_transcribe --once` started without `worker_server._child_env()` (a
manual run, a `watcher run --` probe, a test) parked **10.10 GB of private commit with 0.15 GB resident** —
OpenBLAS sized a per-thread arena for all 20 logical cores and never touched it (private 67x rss). Same import
with the caps at 2 threads: 796 MB instead of 1 369 MB. The rule: the BLAS/OpenMP thread ceiling is written
where the MODULE loads (`archive_transcribe` sets the five vars before its first heavy import; `backend/conftest.py`
does the same for pytest), not only in the launcher's env; and a child that has nothing queued exits before it
loads a model at all (`has_pending_jobs_cheap()` — measured `exit 0 in 1.1 s`, against 1 653.6 MB of model
re-reads for an empty queue).

**3. A measurement that generalises must sample BEYOND the first item.** Verbatim: *"nao beyond 10 seconds,
caralho. A PORRA DO CANAL TEM UMA LISTA DE VIDEOS. PRA CADA PLATAFORMA DO CANAL, TU VAI ESCOLHER ALEM DO
DECIMO VIDEO"* (2026-11-08T09:36). Clicking row 1 measures the row the warm wave already resolved. A gate
that only ever clicks the first row is red-flagged; `scripts/verify-deep-row-1s.mjs` exists for that.

**4. When a bug appears only on his machine, drive HIS browser.** Verbatim: *"ME FALA COMO ESSE BUG SÓ
ACONTECE QUANDO EU USO E QUANDO TU TESTA ESSA PORRA FUNCIONA?"* (2026-11-08T06:03), *"conecta a merda desse
browser q tu ta abrindo"* (06:08), *"para de abrir a porra do novo chrome JA QUE TU TA USANDO O MEU"*
(06:23). If his Chrome is open, measure through it over CDP; do not spawn a second browser, and never a
visible one. Divergence between his run and mine IS the diagnostic, not an excuse.

**5. A new branch is a claim of REACHABILITY, and the test must be RED without it (2026-11-09).** A fix that
adds an `except`, a raise or a guard carries its consumption site: the branch is only "landed" when (a) the
place that CATCHES it is the place the signal is actually raised on the real route, and (b) the new test
fails when the branch is reverted. Two measured failures in one landing: a `PreviewProgressiveReady → 409`
mapping written into `POST /refresh`, which never raises it, while the real master path fell into
`except Exception → 500`; and a helper that re-acquired a non-reentrant `threading.Lock` its only caller
already held, which the tests could not see because they called the helper WITHOUT the lock. Both were
found by one review pass, not by the tests. So: point the test at the ROUTE (or the exact caller), and prove
RED by re-injecting the defect for one run before claiming green.

## Owner rules from retro 2026-11-09 — the ceiling covers LIGHT spawns too, and a ladder never fronts a click

**6. Many light children ARE a heavy job — the cage is not optional because one command "is small".** The
ceiling paragraph above says a *heavy* hand-launched command goes through `watcher run --cpu 40`; today's
stutter DM (`I:/!watcher/state/herdr-inbox/dm-87e79129b909a25d26ed.md`, 2026-11-09) was produced by the
opposite shape: a series of `py -3 -c` one-shots. Each one re-imports `backend/app.py`, `yt_dlp`,
`curl_cffi` and opens `archive.db` (the `yt-dlp remote challenge solver ENABLED …` banner on every run IS
the proof of the re-import), so ten "trivial" probes cost hundreds of MB of module reads and a WAL open
each — measured shape of the DM: `disk=26.68 ms per op≥25`, `creation=34.53/s≥5`, ranked against a watcher
tree whose only children were idle panes. So: **one caged interpreter per QUESTION, not per answer.** All
of a measurement's sub-questions go into one script under `watcher run --cpu 40`, and a question the
running app can already answer is asked over HTTP at `127.0.0.1:7897` — never by booting a second copy of
the app to ask it. Residual, named rather than hidden: `ffmpeg.exe` at ~1.3 MB write / 20 s is product work
(clip generation), not measurement churn — receipt `runs/TC-20261109-kick-live-and-stutter.md`.

**7. A retry ladder that belongs to the background must never run in front of a click.** Measured
2026-11-09: `GET /api/live/kick?slug=totallynotmu1` answered in **21 855 ms** while two other live channels
answered in 452-517 ms, because `services/kick_api_service._get_json` runs `_BACKOFF_MAX_ATTEMPTS = 8` with
a doubling 1→30 s backoff and its `>= 500` branch retries the whole ladder, so one momentary upstream 5xx
costs ~16 s of sleeps before the click is even answered. `origin` was already threaded through the call
chain — the click path just never set it. Now `_USER_MAX_ATTEMPTS = 2` for `origin="user"`,
`kick_live_info(slug, origin=…)` passes it, and `/api/live/{platform}` marks the call `user`. This does not
contradict owner rule 2: no work is abandoned — the fast answer is "not live yet / cached", and the badge
re-polls while the background ladder keeps its 8 attempts. The pattern generalises to every `_get_json`-style
chokepoint in this repo: **a ladder is a background policy; a user-origin call gets at most 2 attempts.**

**8. Never `git stash push`/`pop` in this repo — `pop` is not scoped to what you pushed.** Measured
2026-11-09 while proving a one-file RED arm: `git stash push -- backend/services/kick_api_service.py`
then `git stash pop` did not apply my file, it applied **stash@{0}**, which was another lane's
`WIP on main: 62abf48 merge: apply 6 audit fix branches` — leaving four conflicted paths
(`UU src/App.tsx`, `UU src/components/FrameOverlay.tsx`, `UU e2e/tests/frame-mode.spec.ts`,
`DU .steady-watcher.json`) in the working tree of a repo three lanes are editing at once. Recovered
(`git checkout HEAD -- <paths>`, `git reset HEAD -- <paths>`, stash entry preserved and untouched), but
nothing about it is safe: the pop is one `--theirs` away from silently landing someone else's half-merged
audit. So a one-file revert for a RED arm is `cp file tmp/file.fixed.bak`, edit the copy's source, run the
test, `cp` back — and delete the backup after. If a stash is unavoidable, `git stash push -m <unique-tag>`
and `git stash list` the tag back before popping anything.

**9. Editing `backend/` while the owner's dev stack runs is a measured cost, so batch it (2026-11-09).**
`scripts/dev-all.mjs` polls the backend tree and does `[dev] backend changed: <file> — reloading API` on
**every save** (`tmp/devall.log`), and each API boot spawns `background_server.py`, which imports the whole
backend. Measured during one lane's multi-file landing today: `background.log` accumulated **419**
"background daemon starting" lines and the supervisor held two `run.py` pids at once (uptime 94 s and 0 s);
the watcher filed **five** stutter DMs in the hour. So: land a multi-file change as ONE edit batch per file,
never as a loop of small saves; do not run a heavy suite inside the same window as the edits (the reload
storm competes with the tests); and when a subagent is given backend files, tell it to batch. The daemon
side of this storm is fixed (`background_server._singleton_mutex_held`, 3 488 ms → 106 ms per refused
spawn), so the remaining cost is the reloads themselves.

**MEASURED AGAIN 2026-11-12, from the watcher's side (COMMIT DM dm-56f42ff76e46e8d8ce55).** One lane
editing `backend/services/archive_transcribe.py` in ~10 small `edit` calls put **48
`[dev] backend changed: … reloading API` lines into `tmp/vodrip-devall-supervisor.log` in 40 minutes**
(one per save, no debounce), and the watcher sampled inside that churn: `python.exe(37640)` at
**1.42 GB private commit / 1.71 GB rss, parked**. The API settles at **0.62 GB private / 1.28 GB rss**
once the edits stop, and a bare `import main` + `services.archive_transcribe` costs **0.09 GB**. So
~0.8 GB of the sampled number was the OVERLAPPING second copy a reload leaves behind, not state the
product needs. Declared ceiling, per the watcher's demand (`run.py`, a resident server — its
reservation IS owed): **0.75 GB private commit**, lifetime = the dev stack's; **at most 2 API reloads
per landing** (one `write` per file, never a loop of `edit`s). A multi-edit landing into `backend/`
while the stack runs is a commit-pressure event, and the DM names it as one.

**The ORDER of answers is fixed: optimize, batch, reuse, do it once — a cap comes LAST (owner order
2026-11-12, relayed by the watcher).** A declared ceiling is a decision, never a substitute for making the
work cheaper: the preferable answers are do less, do it once, batch it, reuse a result, make it
incremental, drop the duplicate. A limit that was not measured is not a limit, so every ceiling carries
the number it came from — measured today for this API: **0.68 GB private commit, flat across three real
`POST /api/preview/session` requests** (base 0.68, peak 0.68), settled 0.62 GB, `import` floor 0.09 GB.
That is why the declaration is `0.75 GB` and not larger: the 1.42 GB a parked-commit DM sampled was the
reload churn itself (two APIs alive at once, the 754 646 528 B `.archive.db.embeddings.*.mat.npy` mapped
in both), not a ceiling the process needs. A ceiling chosen to make a knob bind is a guess with a witness.

**The declaration is LIVE as of 2026-11-12** (`[[perf.commit_parked_declared]]` in `I:\!watcher\config\watcher.toml`,
row `match = "vod.rip\\backend"`, `max_gb = 0.75`, scoped by cwd so no foreign `run.py` inherits it). It
REPLACES the 1.0 GB global floor for this process in both directions — measured by the watcher in-process:
0.69 GB silent (`basis=declared`), **0.90 GB raises the DM even though it is under the old floor**, 1.42 GB
raises with `declared_gb 0.75 / floor_gb 1.00` in the evidence. So the number above is not decoration: it is
the boundary this tree is judged by, and raising it without a measurement would be the guess this rule forbids.

## Storage: how many bytes this project generated, and on WHICH disk (owner order 2026-11-08)

A worktree, a clone, a model cache or a build cache lives OUTSIDE the repo, so a `du` of this
directory never sees it. One command answers it, by evidence (`git worktree list --porcelain` plus
every `.git` FILE on any mounted volume whose `gitdir:` points into the project):

```
python I:/!watcher/tools/artifact-census.py --project "C:/Users/Administrador/Desktop/Nova pasta (3)/TESTE/VOD.RIP" --max-seconds 120
python I:/!watcher/tools/artifact-census.py --project <root> --budget-gib 40 --max-seconds 300 --gate
```

`--max-seconds` is NOT optional in practice: without it the walk of every mounted volume ran past **30 minutes**
on this box (measured 2026-11-09, killed at the 1 800 s ceiling) and printed nothing. A cut walk reports
`truncated:true` and `--gate` then refuses a budget verdict (exit 3) — that refusal is the correct answer, never
a pass.

Name-only matches print as UNPROVEN and are never summed, and a cut walk refuses a budget verdict.
Measured context for this repo: 60 registered worktrees (AGENTS.md §storage above), all on `I:`.
First run of the documented command, 2026-11-09 (`--max-seconds 90`, exit 0, 95.7 s): name-only matches
**15.06 GiB, NOT summed** — `H:\VOD.RIP-data` 14.20 GiB, `I:\VOD.RIP-data` 485 MiB, `H:\jcode-target-gnu` 397 MiB,
the rest under 2 MiB each.

**Where the bytes ACTUALLY go, measured 2026-11-15 (`--max-seconds 120`).** The checkout side is small and
is not the thing to chase: **1.87 GiB across 31 checkouts** (of which 2.11 GiB is `node_modules`/`build`
stores, so a fresh clone of this repo is ~200 MiB, not 2 GiB). The space is the CONTENT store, and a budget
DM that lists `build/`, `dist/` and `_internal/` is pointing at the small end:

| root | GiB | what it is |
|---|---|---|
| `H:\VOD.RIP-data\archive.db` | **14.17** | the archive index itself — content, not an artifact |
| `H:\VOD.RIP-data\kd_preview` | 3.84 | warmed preview heads (this project's product) |
| `H:\VOD.RIP-data\previews` | 2.20 | resolved preview bodies |
| `H:\VOD.RIP-runtime\ort-cu12` | 2.88 | a CUDA onnxruntime venv for the ASR port (`runs/TC-...-parakeet-onnx-sotto-port.md`) |
| `H:\VOD.RIP-build` | 1.54 | 47 690 files, regenerable |
| `H:\VOD.RIP-models` | 1.43 | model weights (content) |

So a budget conversation about this project must name `archive.db` and the model/runtime stores, or it is
measuring the wrong 2 GiB. **A `archive.db` this large is the retention question, not a build question** —
`docs` / `backend/services/archive_db.py` own that decision, and deleting it is data loss, never an eviction.

**An orphan-sweep is legitimate and the shape is fixed:** ten `tmp/p{dist,build}*`, `tmp/naexp`,
`tmp/fts-*` and `tmp/gate-profile` directories (1.1 GiB) had **no reference from any tracked file** —
they were killed experiments whose producer scripts were deleted with them. `tmp/.int8-probe.{mat,scale}.npy`
(727 MiB) was referenced only by three dead probes under `tmp/`. Both were evicted on 2026-11-15 by exact
path. The rule that made it safe: **grep the tracked tree for the directory name before deleting; a `tmp/`
directory with no referencing file is dead weight, a `tmp/` directory WITH one is a live fixture.**


## Which log is CURRENT — read this before grepping for a defect (measured 2026-11-10)

`backend/logs/` holds **history, not the live log**: `server-<port>.log*` for ports 7897/7898/7899/7911/49477,
last written 2026-11-05 and earlier (the per-port writer was retired with the dev-stack change). A diagnosis
that greps `server-7897.log` finds nothing for a live defect and can read an Aug 7 line as today's.

The files that ARE current, named per running process:

| file | writer |
|---|---|
| `backend/logs/background.log` | the API's background jobs (rotates to `.1`, `.2`, `.3` at 5 MB) |
| `backend/logs/worker.log` | `archive_transcribe --once` child passes |
| `tmp/vodrip-devall-supervisor.log` | `scripts/dev-all.mjs` — every reload/restart decision |
| `tmp/vodrip-devall-api.log` | the API's stdout under the dev stack (start here for a serving defect) |
| `tmp/vodrip-devall-web.log` | the vite/web child |

`state/preview-timing.jsonl` is the browser-side timing journal (the API goes deaf under load, so it is the
instrument that cannot lose a sample).

## Bend 2 — MANDATORY reference bundle, read before any load-bearing claim (owner, 2026-10-29)
`docs/bend/README.md` is the entry point (ported from consultgpt 2026-10-29, byte-identical copies,
sha256 in that file). Read it, then `docs/bend/BEND_PROOFS_REFERENCE.md`, then
`docs/bend/BEND_LAW_GUIDE.md`. The contract in one line: claims in `LAWS.bend`, proofs in
`PROOF.bend`, gate `bend PROOF.bend --verdict` in WSL `ubuntu-bend` (never `--check-only`), every
law with a negative control that must fail, every law mirrored to the real production function.
The `< 3000 ms` preview requirement is a **budget, never a law**: `scripts/verify-live-preview-3s.mjs`
is the falsifier; Bend proves the pure decision core under it (`src/previewRetry.ts`,
`src/instantPreview.ts`, `src/previewStartTimeout.ts`).
## Companion cookie extension — installed automatically, and it IS the auth path
The app ships its own Chromium extension (`vendor/cookie-extension/src/`, manifest +
`background.js` + `modules/cookie_bridge.mjs`; a second unpacked overlay lives in
`vendor/kick-overlay/`). It is not a nicety: **without its cookie jar YouTube refuses to
extract**. Measured 2026-10-30, same URL and same second, `yt-dlp` on
`https://www.youtube.com/@gaules/live`:

| arm | result |
|---|---|
| no cookies | `ERROR: [youtube] … Sign in to confirm you're not a bot` |
| `%APPDATA%\VOD.RIP\bridge-cookies\youtube.txt` (written by the extension) | `is_live True`, 6 muxed HLS rungs 144p-1080p |

What it does: the service worker collects cookies for `kick.com`, `youtube.com`,
`twitch.tv` only, keeps only names in the keep-lists (`modules/cookie_bridge.mjs`
`KEEP_LISTS`, which MUST mirror `backend/services/cookie_store.py` `KEEP_LISTS`), and
POSTs them to the local bridge (`/api/session/cookies*`, `backend/routers/cookie_bridge.py`)
on change, on page-complete, at install/startup, and on a 10-minute alarm. The backend
re-applies the same keep-list, encrypts with `token_crypto` into
`%APPDATA%\VOD.RIP\cookies.db` (NOT `archive.db`), and exports the Netscape jar the
extractors read.

**Auto-install (no dragging a folder).** `docs/extension-auto-install.md` is the source of
truth. Entry point `POST /api/session/cookies/auto-install` → `_materialize_ext_src()`
stages the unpacked folder at `%APPDATA%\VOD.RIP\cookie-extension\VOD.RIP-cookies\` →
`backend/scripts/cookie_extension_auto_install.ps1` drives Chrome's own
`chrome://extensions` page with UIA (alpha-0 window, focus bounce, Load unpacked, folder
picker by automation id, verified by reading the profile's `Secure Preferences`).
Frontend trigger: `src/lib/cookieAutoInstall.ts`. It is **not** a policy bypass — it is
UIA automation of the manual developer-mode load, because Chrome refuses anything else on
an unmanaged machine. Detect a live install by `GET /api/session/cookies/status`
(`auto_install.installed`, `extension_id`, `platforms.<p>.count`).

**Rule for every performance/auth claim:** measure BOTH arms, cookies on and cookies off,
and say which one the number came from. A single-arm number is not a measurement of the
product the owner runs.

## Browser: agent-browser default.
## Herdr panes (mandatory)
Cap: one visible pane per canonical project across workspaces/worktrees. Create via `python I:/!watcher/tools/herdr-visible-pane-budget.py workspace --cwd <root> --label <id>` only; unknown/already-present projects refuse. Reuse main pane; extra workers headless; no raw create/focus/move/close.

## Mandatory task-resolver and model routing
Use `.agents/skills/task-resolver/SKILL.md` for every non-trivial software task. At invocation, classify acceptance rows as mechanical or judgment-based and immediately implement/wire any missing task-relevant deterministic gate before dependent product edits. Follow `.agents/skills/task-resolver/references/model-routing.md`; model quota never idles or blocks a lane.

## consultgpt — Terminal ChatGPT (No API Key)

consultgpt is installed globally and available as `gpt` and `codeintel` commands.

It uses a **real browser session** to interact with ChatGPT. No API key needed — just log in once.

### Quick Reference

| Command | What it does |
|---------|--------------|
| `gpt "question"` | One-shot question to ChatGPT |
| `gpt -f file.py "review"` | Inject file contents + ask |
| `gpt @src/main.py "explain"` | Same via @file syntax |
| `gpt -s name "question"` | Start named session (persistent) |
| `gpt -s name "follow-up"` | Continue previous session |
| `gpt kill name` | Kill a session |
| `gpt audit` | Full codebase audit |
| `codeintel search "query"` | Search code index |
| `codeintel ask "how does X work?"` | Synthesize architecture answer |

### Code Review Loop (MANDATORY)

Every significant code change must go through this loop:

```
1. codeintel search "concept"     → find relevant files
2. make changes                   → implement
3. gpt -f changed.py "review"     → get ChatGPT review
4. fix issues found               → iterate
5. done                           → only when gpt says pass
```

### File Injection

```bash
# Inject single file
gpt -f backend/services/preview_service.py "Review for bugs"

# Inject multiple files
gpt -f file1.py -f file2.py "Review these two files"

# Line ranges
gpt -f backend/app.py:50-100 "Explain this section"

# @file syntax (inline in question)
gpt "Review @backend/services/preview_service.py for security issues"
```

### Multi-Turn Sessions

```bash
# Start a named session (injects code on first turn)
gpt -s review "Review @src/main.py for bugs"

# Follow-up (context preserved automatically)
gpt -s review "Now fix the issues you found"

# Verify fixes
gpt -s review "Verify my changes are correct"

# Kill when done
gpt kill review
```

### Code Index (codeintel)

```bash
# Index the project
codeintel index .

# Search for symbols
codeintel search "PreviewSession"

# Search for callers
codeintel search "callers of create_session"

# Ask architectural questions
codeintel ask "how does the preview pipeline work?"

# Code health check
codeintel health
```

### Audit Mode

```bash
# Full codebase audit
gpt audit

# Audit specific files
gpt audit --files backend/app.py

# Audit specific folders
gpt audit --folders backend/services/
```

### Flags

| Flag | Purpose |
|------|---------|
| `-f, --files` | Inject files as code context |
| `-s, --session` | Named session for persistence |
| `--no-code` | Skip code injection (required when no files) |
| `--headed` | Show browser window |
| `--auto` | Auto-route based on prompt size |
| `--kill-after N` | Timeout in minutes |
| `--codeintel` | Use index for search (NOT for local file review) |

### Common Patterns for This Project

```bash
# Review a router change
gpt -f backend/routers/preview.py "Review for API correctness"

# Review a service change
gpt -f backend/services/preview_service.py "Check for race conditions"

# Review frontend changes
gpt -f src/App.tsx "Review for React best practices"

# Full backend audit
gpt audit --folders backend/

# Find where a function is used
codeintel search "callers of schedule_youtube_window_hls_mux"
```

### Rules

1. **Always review after changes** — `gpt -f changed_file.py "review"` before commit
2. **Use codeintel first** — search before writing code
3. **Don't mix --codeintel and -f** — they're different paths
4. **--kill-after on long runs** — prevent runaway processes
5. **CLI only** — use terminal commands, not workarounds

### Windows/PowerShell Notes

- `--files a b c` works with space-separated paths
- Use `--` to separate flags from question: `gpt -f a.py -- "review this"`
- Progress prints to stderr, response to stdout

## A paint on this box comes from the HARNESS's shell spawn, not from this repo (measured 2026-11-12)

Every `bash` call this agent makes is spawned by the omp CLI, and omp decided `windowsHide` from a
`kernel32!GetConsoleWindow()` probe: `dist/cli.js` `adn()` -> `windowsHide: r`,
`r = !hostHasInheritableConsole`, `hostHasInheritableConsole` = `GetConsoleWindow() != 0`. Under herdr
every omp runs with stdout on the pane's **ConPTY**, so the probe answers "true", `windowsHide`
becomes **false**, and the child `bash.exe` asks the kernel for a console: Windows allocates a
`conhost.exe` **child of bun** and Windows Terminal - the default terminal app - paints it on the
owner's screen. The row that proves the mechanism is `bun.exe(36400) -> conhost.exe(36560)`, while
every pseudoconsole host on the box is a child of `herdr.exe(23668)`, so the pane's own ConPTY was
never the painter.

A ConPTY is **not** an inheritable console, and that is the whole defect: a process holding a
pseudoconsole handle cannot hand it to a child, so "the parent has a console" must NEVER be used to
skip `windowsHide: true` / `CREATE_NO_WINDOW`. Three sites carried the wrong premise in one file
(`adn()`, `ZSt()`, `lFa()`) and were patched on 2026-11-12; a fresh omp process is what proves it,
because the running one keeps the old code in memory.

## Diagnostics must never flash a console on the owner's desktop

**Owner report, 2026-10-27: "are you the one opening and closing a terminal on my
screen? fix it." Yes.** Two routine diagnostics did it, and neither was visible
from inside the agent:

- `subprocess.run(["powershell", "-Command", "Get-CimInstance Win32_Process …"])`
  to find the API pid;
- `py-spy record|dump --pid …` for CPU attribution.

Both are **console programs**. A child does not inherit a hidden window from a
hidden parent: Windows gives a console app its own console unless the *parent*
sets the flag **at creation time, per call**. So every one of those calls popped a
black window open and shut on the owner's screen while he was working.

The rule:

1. **Do not spawn a child to ask a question a library answers.** Finding the API
   pid, its thread count, RSS or CPU is `psutil` — no child, no window.
2. **If a child is unavoidable, launch it hidden.** Use `tmp/nowin.py`
   (`run`, `popen`, `pyspy`) — it sets `CREATE_NO_WINDOW` plus a `SW_HIDE`
   `STARTF_USESHOWWINDOW` on Windows. Never a bare
   `subprocess.run(["powershell"|"cmd"|"py-spy"|"taskkill", …])`.
3. **`py-spy` is always `nowin.pyspy([...])`**, never a direct shell call.
4. Same rule for anything else console-shaped a diagnostic reaches for:
   `tasklist`, `wmic`, `taskkill`, `ffmpeg`, `yt-dlp` probes.
5. **No top-level window of ANY kind, from anything you launch — including inline
   commands and subagent eval cells.** Measured 2026-11-07 18:37: a lane proved its
   window sensor alive by creating a `System.Windows.Forms.Form` with `Opacity 0.01`
   at `(-3000, -3000)` for 1.2 s. Reasoning "it is invisible" is wrong twice: the
   sensor classifies by the window object (`popup=True`, journal `terminal_flash`,
   1.14 s lifetime), and Windows still composites a frame for it. The owner saw it
   and complained again. The rule is mechanical: **a liveness control must not create
   a window** — use a real artifact that already paints (a logged `window_shown` pair
   from the journal) or an in-process synthetic handle. A control that has to show a
   window to work is not a control on this box.

   This half is invisible to the repo guards below (`test_no_console_children.py`
   greps files; an eval cell is not a file), which is exactly why it is written here:
   the lane that ran it had read the section above and still concluded "hidden".

This is not cosmetic. The owner is watching the screen while these run; a
diagnostic that takes over his desktop is a diagnostic he will forbid, and then
the measurements stop happening at all.

## Testing rule: the FULL user path — never test the backend in isolation

**Testing preview timing or any user-facing behaviour through the backend alone is
misleading.** The backend is one link of a chain; the user's real experience is
`browser → Vite proxy → backend → external (YouTube/Kick/Twitch)`, and every link
adds variables an isolated test silently drops:

- the **Vite dev proxy** — cold transforms, the fail-fast 8s lanes, connection reuse, the IPv4/IPv6 bind
- the **browser** — connection pool, Happy Eyeballs IPv4/IPv6 fallback, cached modules, the pre-React loader
- the **app's own background state** — the startup warm wave, the archive scheduler, rate budgets, the archive cache
- **real concurrency** — the owner plays a game; Steady Watcher throttles; other tabs are open

**So: when you measure a user-facing path (preview start, archive freshness,
download start, search), drive it the way the user does** — the browser, through
the proxy, against the *running* app — and read the real timings from the page's
own network timeline (`chrome-devtools` → `list_network_requests`, or the page's
Performance API). Backend-only checks are for *unit* questions ("does this
function return the right thing?"), never for *latency or freshness* claims.
If you must isolate a link, say so in the same breath as the number and label it
backend-only.

## A gate that cannot print a verdict is not a gate (measured 2026-11-08)

Three times today a run reported a failure that did not exist, or hid one that did, and every time the cost
landed on the owner. The rules below are each attached to the number that produced them.

- **Never quote a failure count from a run that printed no summary.** The full backend suite died mid-run at
  57-82% with **rc=1, no traceback and no summary**; I reported the count anyway. If the summary line is
  absent, the run is an INFRASTRUCTURE result, not a test result — say "the instrument died", name how far it
  got, and bisect with a slice instead of re-running 3 212 tests.
- **`timeout_method = thread` kills the whole process.** `pytest-timeout` calls `os._exit(1)` on a per-test
  timeout (read in `site-packages/pytest_timeout.py`), which is why a slow test takes the entire run with it.
  Keep `timeout` in `pytest.ini` (180 s — it must exceed any child's own `hidden_spawn.run(timeout=120)`, or the
  child never gets to say what it saw), and when capturing output to a file use `PYTHONUNBUFFERED=1`, or the
  plugin's stack dump is lost with the process.
- **A ceiling that makes the landing gate unusable is not a ceiling.** At IDLE priority with the owner at the
  keyboard the same suite went from 863 s to over 52 min; that run was CANCELLED rather than reported. Gate runs
  use `VODRIP_TEST_CAGE=below` (BELOW_NORMAL: yields to every interactive thread, still finishes), and every
  hand-launched heavy command goes through `py -3 -m watcher run --cpu 20 --` — 20 %, not 40, while the owner is
  working.
- **A 40 % job ceiling is a cost ceiling, not a work ceiling.** The work must still finish (owner rule: optimize,
  never stop); the number is what the machine is allowed to give it.

## Fleet gate: one heavy lease, machine-wide, before anything expensive

**This box is shared with other projects and other lanes.** Before a heavy build,
a full test suite, code indexing, a benchmark, or a mutation campaign, ask the
central gate:

```powershell
py -3 "I:\!manager\tools\performance-gate.py" status
```

Then take the **exclusive heavy lease** and release it when the command returns:

```powershell
py -3 "I:\!manager\tools\performance-gate.py" acquire --kind heavy --owner vod-rip --ttl 1800
py -3 "I:\!manager\tools\performance-gate.py" release --owner vod-rip
```

A **bounded** suite may take a light lease (`--kind light --ttl 600`; the TTL is
capped at 300 s while the gate is amber). Exit codes: `0` green / granted, `1` red
or refused, `3` usage error or corrupt lease state. `renew --id <lease-id>` keeps a
long run's lease alive; `validate` is the pre-dispatch check for a token you
already hold.

**When the gate is RED, do not start those commands.** Keep working on source
inspection, code and doc edits, and static review — that is not a stop, it is a
change of instruments.

**Steady Watcher (`http://127.0.0.1:47891/status`) and any battery governor are
extra signals, not permission.** They describe the local machine's mood; they must
never authorize heavy work around the central gate — two lanes each reading "my
machine looks fine" is exactly how the fleet goes red.

Record the gate **status and the metrics it printed at that moment, with the date,
in the task receipt** — not in this file. Capacity readings (commit pressure, disk
latency) move minute to minute, so a number written into the reusable instructions
becomes a stale fact the next agent trusts. Re-run the command instead of quoting
this paragraph.

**Archive questions have ONE instrument:** `py -3 scripts/archive-census.py [transcripts|queue|--json]`
(`--db` for another copy). Coverage per platform, the videos with no transcript and no recorded reason, and the
`archive_jobs` ledger in a single 3.6 s read-only pass over the 12 GB `archive.db`. Do not answer those questions
with ad-hoc queries: four separate scans in one hour were the 8.7 MB/s single-process io the watcher charged to
this box (measured 2026-11-09). A new question is a new SUBCOMMAND of that file.

**Live-app questions have ONE instrument:** `py -3 scripts/probe.py`.

It exists because one session (2026-11-14) filed **six false findings in a row**, each one the same defect:
the probe asserted a contract the app never had. Every mode below prevents one of them *by construction*:

| Mode | Kills the class |
|---|---|
| `routes [-f word]` | invented routes: the list comes from `/openapi.json`, not memory |
| `keys <PATH>` | wrong payload key: prints the REAL top-level keys |
| `get <PATH> <a.b.c>` | silent `None` reads: names the missing segment and the actual keys |
| `session <URL>` | *one* session, polled by its own id, media branch chosen by its own `kind` (hls -> `master.m3u8`, progressive -> `stream.mp4`), body read with a byte LIMIT |
| `matrix <file>` | averages hiding one bad arm: one printed row per arm |

Two rules it enforces that cost this repo real hours: **never re-POST to poll** (a second POST is a *different*
session — that is how "the resolve never settles" got filed against a resolve that settled in 15 s), and **a
latency verdict above `QUIET_CEILING_PCT` is VOID** unless `--allow-busy` is passed (61% CPU from a neighbour
made frames look like product failures). Exit 3 means *the instrument could not answer* — no claim may be made
from that run. `py -3 scripts/probe_selftest.py` proves the arms still hold (11 assertions, ~4 s).

**Killing a process is `py -3 scripts/prockill.py`.** Never hand-roll a psutil sweep keyed on `cmdline`: an
argv that merely mentions a path is not a process of that path, and matching one terminated the owner's editor
(2026-11-14). The tool matches on image name plus an optional image-path prefix, is a DRY RUN unless `--yes`,
prints each target's pid/exe/argv first, and aborts the whole run when a `--protect`ed image appears in the
target set.

**`/api/channels/live-status` has ONE shape, and reading it wrong reports "nothing live".** The per-channel
payload is `{"live": [ {"is_live", "platform", "title", "url", "viewers", ...} ], "channel_id", "name"}` —
`live` is a LIST of entry objects, and the platform is a FIELD INSIDE each entry, not a key on the channel.
Measured 2026-11-14: two censuses that iterated `status["kick"]`/`["twitch"]`/`["youtube"]` printed **zero
live** while the same response carried **20 live rows across all three platforms** (`stale` counts channels
queued for refresh, not failures). Before reporting "nothing is live", print the payload's own keys with
`probe.py keys`, then count `e["is_live"] is True` over `status["live"]`.

**A live tile opens on POINTER ENTRY, not on the press.** A harness that dispatches `mouseMoved` +
`mousePressed` in the same tick reports `videos: 0` on a tile a hand plays in one press — measured 2026-11-14,
the same tile read `videos: 1, readyState 4, playing` after a 400 ms dwell. `clickOn` in
`scripts/verify-owner-browser-arms.mjs` now dispatches the enter events and waits 120 ms before pressing.

## Defects: BUG-HUNT while it is live, postmortem after it is dead

**Active diagnosis stays in BUG-HUNT.** Its evidence artifacts in this repo are
`runs/DIAG-*.md` (measured diagnosis) and `runs/TC-*.md` (task record: scope,
invoker, controls, rollback, evidence). The adoption table is in
[`docs/instrumentation-protocol.md`](docs/instrumentation-protocol.md); the
task-card / investigate / verify vocabulary is E2/E4/E7 of
[`docs/unified-procedure.md`](docs/unified-procedure.md); the mutation and red-arm
machinery is [`docs/laws.md`](docs/laws.md). **Read that protocol before starting a
hunt — it is not restated here.**

**Once the failure is contained or a meaningful near miss is understood, run the
postmortem.** Mandatory, not optional, for anything that reached the owner:
[`.agents/skills/postmortem/SKILL.md`](.agents/skills/postmortem/SKILL.md) — the
canonical copy, and the path OpenCode discovers (`.omp/skills/postmortem/` is a
one-line adapter). It carries the workflow, the minimize/replay procedure, the
receipt template and the repo traps.

Two things carry over from that protocol and are not droppable on a hunt: the cited
command is **re-run** (a `CACHED GREEN` is not evidence), and the check is shown
able to **fail** (focused mutation/revert) wherever that is feasible.

**Bounded checks.** One heavy command at a time; an OOM mid-diagnosis destroys the
evidence you were collecting. Respect the fleet gate above.

### Minimizing a live repro: `tools/delta_minimize.py`

Shrink the trigger with the bounded reducer, not by hand-halving and not by
guesswork. It is the only reducer in this tree (checked 2026-10-24), and §4 of the
bug-hunt skill hands its work to it.

```powershell
py -3 tools/delta_minimize.py --input case.txt --out-dir <lane-scratch> `
  --cmd '["py","-3","tmp\repro.py","{case}"]' --timeout 20 --max-trials 200
```

- **The oracle is the reproduction itself.** `FAIL` needs `--fail-rc` (default `1`)
  *and*, when given, the `--fail-match` signature in the output. A different failure
  is `UNKNOWN` — a reducer that changed the failure class has found a second bug.
- **Exit codes are verdicts, never causes:** `0` MINIMIZED · `1` UNKNOWN ·
  `2` NO-REPRO · `3` USAGE.
- **Bounded by form:** at most `--max-trials` oracle runs. Each run is bounded on
  wall clock as a process **tree**, not only as the direct child, and the bound
  holds when the direct child exits first: on Windows the job object is created
  **before** the oracle exists, the child is spawned suspended, assigned to the
  kill-on-close job, and only then resumed, so no oracle code — and no descendant
  it spawns — can run outside the job (measured 2026-10-24: the child's first
  instruction reports `IsProcessInJob` true, and a descendant spawned as the
  root's first act never writes its marker). `taskkill /T` needs a live root and
  is not used. If the job cannot be created or assigned, the trial refuses with
  `UNKNOWN` (`tree-guard-unavailable:...`) before any oracle code runs, and a
  degraded guard can never produce `MINIMIZED`. On POSIX the oracle's own
  process group is signalled; that branch is unmeasured on this Windows host.
  Silence before `min(--timeout, --first-output-timeout)` is killed as
  `first-output-timeout`. Kill and pipe-drain cleanup are themselves bounded, so
  the ceiling is `max_trials * (--timeout + 5 s)`, not `max_trials * --timeout`,
  and a trial whose root exits while a descendant holds stdout returns inside
  that margin (measured 1.12 s at `--timeout 1`, against 8.24 s before). A
  timeout, a spawn error, an unexpected exit code or an exhausted budget is
  `UNKNOWN` — never "the bug stopped happening". The report's `tree_guard` field
  names the mechanism that bounded the tree.
- **The pair is the finding:** `minimal.txt` (1-minimal failing case) **and**
  `neighbor.txt` (the single-element removal that PASSES). No passing neighbour
  means no result, so the verdict is `UNKNOWN`.
- **Publication is atomic and versioned:** `report.json` is authoritative, is
  atomically replaced at run start (`INCOMPLETE`) and at the end, and is the
  commit point. `minimal.txt` and `neighbor.txt` are installed as one pair by a
  `MINIMIZED` run: each target's previous bytes are read first, and if the second
  replace — or the write verification — fails, every changed target is restored
  before the error is reported, so the previous verified pair stays byte-identical
  (measured 2026-10-24: a read-only `neighbor.txt` fails only the second write and
  both files are unchanged afterwards; with the restore removed the same control
  goes RED). Two files cannot be replaced by one atomic syscall, so a consumer
  must accept the pair only from a `MINIMIZED` report, whose `minimal_sha256` and
  `neighbor_sha256` bind it; a crash between the two replaces leaves `report.json`
  at `INCOMPLETE`. A failed run's own report has `artifacts: {}` and makes no
  result claim — `retained`, `removed` and `elements_out` are null on every
  non-`MINIMIZED` report, including a `publish-error` — and its archived report is
  corrected to the same `UNKNOWN` verdict rather than left claiming `MINIMIZED`.
  Every run that reaches the reducer is archived under `runs/<run_id>/`; the
  top-level pair is the latest verified one. **One output directory is one
  writer:** an OS advisory lock is taken before anything is published, so a second
  concurrent invocation exits `1` with `output-dir-in-use` instead of racing the
  first one's report, pair and archive, and the kernel drops that lock if a writer
  dies. Managed output paths that already exist as symlinks or hardlinks are
  refused.
- **Deterministic:** element order is preserved, splits are stable, and no clock
  value enters `report.json`. A non-deterministic oracle invalidates the
  minimization — say so; do not average it away.
- Its `--selftest` carries positive, negative and unknown arms plus a Windows
  `pair-commit` arm that fails if a failed second pair write can split the pair; it
  is a single-input instrument, not a mutation campaign, and it stays inside the
  fleet gate above.

The evidence paths do not change: `runs/DIAG-*.md` for the measured diagnosis and
`runs/TC-*.md` for the task record. The reducer writes only into the `--out-dir`
you hand it; a managed path that is already a symlink or hardlink is refused
rather than followed.

## Browser Extensions

- Kick Overlay (Twitch ad-kill): `vendor/kick-overlay/`
- Cookies (VOD.RIP cookie/po_token): `vendor/cookie-extension/src/` — installed from the `VOD.RIP-cookies` subfolder (staging: `%APPDATA%\VOD.RIP\cookie-extension\VOD.RIP-cookies\`)
- **Install/update mechanism** (silent UIA installer + zero-window reload, every trap): `docs/extension-auto-install.md`. Read it before touching `backend/scripts/cookie_extension_auto_install.ps1` or the `/api/session/cookies/auto-install` route.

### Auto-install, verified 2026-10-20

**It is UIA automation of the manual flow, not a Chrome-policy bypass**, and that distinction is the whole design: Chrome/Edge refuse sideloading except through Developer mode → `Load unpacked`. The script opens `chrome://extensions`, turns Developer mode on, clicks *Load unpacked*, drives the folder picker and verifies. The user never drags a folder; Chrome still sees a normal unpacked developer load.

Pieces (all in-tree; this used to live only in the manager repo):

| piece | path |
|---|---|
| route + orchestration | `backend/routers/cookie_bridge.py` (`POST /api/session/cookies/auto-install`) |
| silent installer | `backend/scripts/cookie_extension_auto_install.ps1` |
| visible fallback | `backend/scripts/manual_extension_manager_tab.ps1` |
| browser detection | `backend/services/browser_detect.py` |
| frontend trigger | `src/lib/cookieAutoInstall.ts` |

Flow: `_materialize_ext_src()` stages the unpacked folder → `_find_browser()` (chrome/msedge/brave) → thread → `powershell -File cookie_extension_auto_install.ps1 -ExtensionDir <dir> -Browser <browser>` → the script prints ONE JSON line → the route records it in `auto_install`. Nothing runs browser-side afterwards: a fresh install fires `chrome.runtime.onInstalled`, and the service worker pushes cookies by itself (`cookies.onChanged`, `tabs.onUpdated`, a 10-min alarm, a 30-s poll of `/api/extension/status`). There is deliberately no "wake tab" — the old `_wake_extension_browser()` looked the browser up by PLATFORM name and never ran.

**`installed: true` does NOT mean cookies exist.** These are separate facts and conflating them cost real debugging time:

```jsonc
// GET /api/session/cookies/status — measured 2026-10-20 01:05
{"paired": true, "enabled": true, "bridge_ready": true,   // bridge + SW alive
 "auto_install": {"state":"done","installed":true},        // extension IS loaded
 "platforms": {},                                          // NO cookies stored
 "youtube_authenticated": false}
```

With `platforms: {}` the authenticated InnerTube race still answers, but with **`formats=1 heights=[360]`** — no 720/1080 tier — and yt-dlp logs `Sign in to confirm your age`. The extension is only useful once a logged-in profile exports: the popup's export (or the SW alarm) is what fills `platforms`. **Installing it is not the fix; exporting a signed-in session is.** Verify with `platforms` being non-empty and `youtube_authenticated: true`, never with `installed`.


## Runtime logs

- Application/server error log: `%APPDATA%\VOD.RIP\logs\errors.jsonl` (override the data root with `VODRIP_APP_DATA`).
- The error log retains the latest 500 sanitized error records; the running API exposes them at `GET /api/errors/latest?limit=500`.
- Dev supervisor stdout/stderr logs: `tmp\vodrip-devall-api.log` and `tmp\vodrip-devall-web.log`.
- **Which file is live, measured 2026-11-10:** `tmp\vodrip-devall-api.log` is the API's own output when the stack runs under `scripts/dev-all.mjs` (last line within seconds of now); `tmp\vodrip-devall-supervisor.log` is the supervisor; `backend\logs\worker.log` is the transcribe worker; `backend\logs\background.log` is the archive tick loop. **`backend\logs\server-<port>.log` is written ONLY when the API is started by `backend\dev_server.py`, which this stack is not** — on 2026-11-10 that directory held six such files spanning 2026-08-07..11-05 while :7897 was serving, so `server-7897.log` answered nothing about a live defect and an Aug 7 line could be read as today's. `dev_server.py` now deletes a dead port's file past 7 days at start (`_prune_dead_port_logs`); before citing any log line, check its own timestamp against now.

## The live archive.db lives on H: (learned 2026-10-04)

**As of 2026-10-19 there is exactly ONE `archive.db` on this machine: `H:\VOD.RIP-data\archive.db`.** The two orphaned predecessors this section used to document were merged and deleted (owner-approved — see "The orphans — GONE" below for the exact row counts that were carried over). Before that they were read by mistake repeatedly, and every count from either was wrong.

| path | size | last write | status |
|---|---|---|---|
| `H:\VOD.RIP-data\archive.db` | **9.63 GB** (measured 2026-10-19 22:38) | written continuously | **LIVE — the only one left** |
| `C:\VOD.RIP-data\archive.db` | — | — | **deleted 2026-10-19** (293 videos merged first) |
| `G:\VOD.RIP-data\archive.db` | — | — | **deleted 2026-10-19** (244 videos merged first) |
| `%APPDATA%\VOD.RIP\archive.db` | — | — | **deleted 2026-10-19** (nothing unique) |

This has already caused three wrong reports. An orchestrator read the `%APPDATA%` orphan, found no `rate_limit_events` table, and reported twice — with a formatted table — that rate history was inert in production. It is not: the live archive has that table with 33 rows. A backlog plan was then built on the orphan (1,161 videos / 3,723.6 hours). The live archive holds 12,715 videos / 27,631 hours / 1,216 videos with transcripts. A third agent re-read the orphan and repeated the first error. (Measured read-only on 2026-10-04. The live DB keeps growing — re-measure, do not reuse these totals.)

### ideos.platform is stored LOWERCASE — never hand-type it in a query

youtube, 	witch, kick. NOT YouTube. A filter written as
`platform = 'YouTube'` returns **0 rows**, and zero rows reads exactly like
"that platform's backlog is done". It is the same class of error as the
orphan-DB mistake above: a wrong query is worse than no query, because the
result looks like a finding. This one was made on 2026-10-05 and briefly
reported the YouTube backlog as 0; the real figure was 7,119.

**Enumerate the values, never type them.** `SELECT platform, COUNT(*) FROM
videos GROUP BY platform` — the column also carries no UNNORMALISED
variants, so a filter that returns nothing is a filter that is wrong.

Re-measured 2026-10-05 07:17, read-only from `H:\VOD.RIP-data\archive.db`
(7,543.8 MiB, 33 tables, 13,054 videos, 3,104,739 transcripts): backlog =
videos with NO `transcripts` row, joined `videos.video_id =
transcripts.video_id`:

| platform | videos | hours |
|---|---|---|
| youtube | 7,119 | 9,062.1 |
| twitch | 4,126 | 17,610.6 |
| kick | 594 | 1,766.9 |
| **total** | **11,839** | **28,439.6** |
### How the path is resolved

```text
_db_path()                            archive_db.py:340
├─ VODRIP_ARCHIVE_DB (env)            archive_db.py:341   — unset
└─ data_dir() / "archive.db"          archive_db.py:356
   ├─ VODRIP_DATA_DIR (env)           disk_hygiene.py:169 — unset
   ├─ settings.data_dir               disk_hygiene.py:174 — "" in the live settings.json
   └─ auto tier (speed-first)         disk_hygiene.py:180-183
      fastest_disk()                  disk_detect.py:131  — answers "H:"
      → <drive>\VOD.RIP-data
```

Every override is unset and `settings.data_dir` is empty on this box, so the answer falls all the way through to the auto tier: `H:\VOD.RIP-data\archive.db`.

`_migrate_db_to_data_dir()` (`archive_db.py:374`) is what walked the database along that chain — `%APPDATA%` → `G:` on 2026-09-17, then `G:` → `H:` later — **copying** at each step and leaving every predecessor behind.

### Env overrides the code actually reads (learned 2026-10-05)

Only three of these were documented before this table. The rest are live and undiscoverable, which is the same defect as a lying knob in reverse: a feature the owner cannot find is a feature the owner never uses. Every row is a real read, verified in the AST; the default lives at the cited line and is deliberately NOT restated here, so this table cannot drift away from the code.

| variable | read at | what it moves |
|---|---|---|
| `VODRIP_ARCHIVE_DB` | `archive_db.py:341` | the live archive DB file (whole path) |
| `VODRIP_DATA_DIR` | `archive_db.py:334` | the data root the auto tier starts from |
| `VODRIP_APP_DATA` | `settings.py:21` | `%APPDATA%\VOD.RIP` — settings.json, logs |
| `VODRIP_CACHE_DIR` | `settings.py:45` | yt-dlp cache, transcript-fix cache, temp |
| `VODRIP_ARCHIVE_DIR` | `routers/disk.py:47` | the archive media folder, when not in settings |
| `VODRIP_COOKIE_DB` | `cookie_store.py:70` | the cookie store DB (separate from the archive) |
| `VODRIP_EMBED_MODEL` | `archive_embed.py:43` | semantic-embedding model directory |
| `VODRIP_WHISPER_CACHE` | `archive_embed.py:61` | per-model weights cache (beats `VODRIP_CACHE_DIR`) |
| `VODRIP_EMBED_CACHE` | `archive_embed.py:97` | embedding output cache |
| `VODRIP_EMBED_BACKFILL` | `app.py:791` | on by default; set `0` to skip the backfill |
| `VODRIP_KICK_GATE_FREEZE_SEC` | `kick_gate.py:38` | how long a Kick 403/429 streak freezes Kick |
| `VODRIP_YT_GATE_FREEZE_SEC` | `yt_gate.py:35` | how long a YouTube bot-gate freezes YouTube jobs |
| `VODRIP_TRANSCRIBE_WORKERS` | `archive_transcribe.py:113` | CPU ASR slots; `0` = GPU-only on a CUDA host |
| `VODRIP_NO_CUDA_LIBS` | `archive_transcribe.py:1390` | force the CPU path even with a GPU |
| `VODRIP_WHISPER_DEVICE` | `archive_transcribe.py:368` | pin the ASR device (supersedes auto-detect) |
| `VODRIP_MAX_DOWNLOAD_BYTES` | `routers/downloads.py:71` | per-download size ceiling |
| `VODRIP_NO_DAEMONS` | `app.py:128` | `1` = no background daemons (debug). **NEVER use it to measure latency.** |
| `VODRIP_TAKE_PORT` | `server_lifecycle.py:456` | take a busy API port instead of failing |
| `VODRIP_SKIP_PORT_RELEASE` | `run.py:85` | skip the pre-bind port release |
| `VODRIP_ALLOW_PIP_INSTALL` | `run.py:103` | allow the dev path to shell out to pip |

### `VODRIP_NO_DAEMONS=1` is a MEASUREMENT TRAP (learned 2026-10-15, expensively)

It is documented as "no background daemons (debug)". What it actually does is
different in kind, and four rounds of diagnosis were built on the difference.

Measured, same frozen build, same box, same harness, ONE variable:

| warm wave | `VODRIP_NO_DAEMONS` | result |
|---|---|---|
| on  | **set** | server stops answering; process alive at 600+ MB with NO listener; connections refused |
| off | **set** | server stable 220 s |
| on (source) | unset | server stable 190 s; panel 0.02 s |
| on (frozen) | **unset** | server stable 190 s; panel 0.04-0.17 s |

Six live previews, A/B, 12 reps: **11 of 11 TIMEOUTS with the flag set, 12 of 12
PLAYED without it.** With it unset and after the cold-load reps, 8 of 8 consecutive
reps land at <= 2.49 s.

So the flag does not make the app lighter, it makes it a DIFFERENT app: the HTTP
listener dies under load while the process stays alive. That symptom is
indistinguishable from a real app defect, and it produced these wrong conclusions
in commits that are still in the history:

- "the stale install does not boot" (rounds 100-101)
- "six 20 000-row panel fetches stall every preview" (457a66c, walked back in d600e3b)
- "the startup warm wave kills the server" (d600e3b, refuted in f43739e)

**The rule: never measure latency, boot time, or server stability with this flag
set.** Use it only when you deliberately want the daemons out of the way for a
unit-level check.
**One knob in the tree is RETIRED and does nothing:** `VODRIP_TRANSCRIBE_GPU_COPIES` is annotated `# DEPRECATED, IGNORED` at `archive_transcribe.py:115` and is read nowhere except the module self-check. Multi-copy ASR was removed; the budget is one shared-model CUDA slot. `todo.md` used to list it as a live dial — `backend/tests/test_env_knob_truthfulness.py` now fails if any doc advertises it as working, or if a live read path is reintroduced.

Naming a knob in a doc is a claim the code must honour. Before documenting one, confirm the read exists; before trusting one, confirm it is not on this retired list.

### The rule

**The log directory and the database directory are resolved by different code and can disagree.** Logs go to `%APPDATA%\VOD.RIP\logs\errors.jsonl` (`backend/services/error_log.py:62` — anchored to appdata, not to the data disk); the database goes through `disk_hygiene.data_dir()`. `errors.jsonl` is written there daily, which is exactly what keeps the stale `%APPDATA%` archive looking like the production one.

- **Logs in `%APPDATA%` do NOT mean the database is in `%APPDATA%`.**
- **Before quoting any count, name the exact file you read** — full path, in the same breath as the number.
- When in doubt, re-run the check below. Do not reason from log freshness.

### Verify which file is live (read-only)

```powershell
Get-ChildItem "$env:APPDATA\VOD.RIP\archive.db","G:\VOD.RIP-data\archive.db","H:\VOD.RIP-data\archive.db" -EA SilentlyContinue | Sort-Object LastWriteTime -Desc | ForEach-Object { "{0,-46} {1,6:0} MB  {2:yyyy-MM-dd HH:mm}" -f $_.FullName, ($_.Length/1MB), $_.LastWriteTime }
```

The newest write is the live archive. On 2026-10-04 that was `H:\VOD.RIP-data\archive.db`, 7,537 MB, 2026-10-04 22:25 — the two orphans were 17 days and 18 days stale respectively. This command only stats files; it opens nothing and writes nothing.

### The orphans — GONE, merged and deleted 2026-10-19 (owner-approved)

**Status as of 2026-10-19: only `H:\VOD.RIP-data\archive.db` exists.** The two
predecessor files were merged and then deleted, on the owner's explicit
instruction, after a set-difference proved what each held:

| file | unique videos | carried into H: | now |
|---|---|---|---|
| `C:\VOD.RIP-data\archive.db` | 293 | 293 videos, 103,499 messages, 20 archive_jobs | **deleted** |
| `G:\VOD.RIP-data\archive.db` | 244 | 244 videos, 98,687 messages, 1 alias, 2 archive_jobs | **deleted** |
| `%APPDATA%\VOD.RIP\archive.db` | 0 | nothing | **deleted** |

Live archive afterwards: **18,696 videos · 4,051,807 transcript segments ·
16,969,566 chat messages.** DB files freed 1.67 GB; the now-orphaned data-root
caches (`C:\VOD.RIP-data` 0.49 GB, `G:\VOD.RIP-data` 1.65 GB — preview caches,
pytest scratch and three redundant Parakeet Redux copies verified byte-size
identical to `H:\VOD.RIP-models\parakeet-models\sherpa-onnx-nemo-parakeet-redux`)
were removed too. Nothing outside `H:` remains.

**The cause is now pinned shut, and that is the part that matters.**
`settings.data_dir` was `""`, so every boot went through the auto tier and
`fastest_disk()`; the 2026-10-19 dev boot answered `C:` instead of `H:`, so the
day's ingest landed in a fresh 1 GB archive while the 9.6 GB live one went
untouched — a different, smaller archive in the same UI. That is the same class
as the "wrong file" trap below, not a historical curiosity. `settings.data_dir`
is now the literal `H:\VOD.RIP-data`, which the resolver reads **before** the
probe (`disk_hygiene.data_dir()`: env → settings → auto tier), so a transient
free-space probe miss can no longer choose the system drive.

The text below is kept as the generic warning, not as a description of files
that exist. **Deleting or merging any archive is still the owner's decision, not
a worker's** — and `grep`-ing the tree is still not how you find a reader of a
stale file.

Both predecessors were still on disk until 2026-10-19 and misled readers for
weeks. **Deleting them is the owner's decision, not a worker's** — do not clear
them as part of "cleanup" or disk-pressure work. Report their existence; let the
owner choose.

**The two are NOT equally safe to delete — check before recommending either.** Comparing `(platform, video_id)` sets against the live archive on 2026-10-05:

| orphan | videos | rows absent from the live archive | verdict |
|---|---|---|---|
| `%APPDATA%\VOD.RIP\archive.db` | 1,161 | **0** | a strict subset — nothing unique is lost |
| `G:\VOD.RIP-data\archive.db` | 2,309 | **244** | holds 244 videos the live archive does not — deleting it destroys rows unless they are merged first |

The live archive keeps growing, so the 244 is a floor, not a fixed number. Re-measure before acting on either row, and re-derive it the same way: open the live archive and each orphan with `file:<path>?mode=ro` (read-only URI — never a plain `connect()`, and never a `mode=rw` write), read `(platform, video_id)` from `videos` in each, and set-difference. Do not run a merge on the owner's initiative either — that writes to the live database.

**A fresh `-shm` mtime is a genuine "someone just read the wrong file" signal — but only in that direction.** When the `-shm` moves while `archive.db` and `-wal` stay frozen, something opened that database read-only: a WAL connection touches the shared-memory index on open, which a plain file copy or a live app write would not do. Measured 2026-10-05 07:11, `G:\VOD.RIP-data\archive.db-shm` had been written 06:39 that morning while its `archive.db` and `-wal` were frozen at 2026-09-17 — a process had the **wrong archive** open half an hour earlier. The trap is not historical.

**The converse does not hold, and the live database is the control that proves it.** `H:\VOD.RIP-data\archive.db-shm` sat frozen at 02:02 on 2026-10-05 while its `archive.db` was rewritten at 13:32 and its `-wal` at 13:33 — an actively written database whose `-shm` had not moved in 11 hours. So a *stale* `-shm` is not evidence that nothing is reading a file; the index mtime only records some accesses. Check a fresh one before recommending a delete, and never read a still one as clearance.

**It recurs, and it is not this repo.** The same `-shm` moved again to 07:17 with `archive.db` and `-wal` still frozen at 2026-09-17. No committed code path opens that file: the only `G:\VOD.RIP-data` literal in the tree is `backend/tests/test_data_dir_pin_cache.py:39`, a stub path the test compares and never opens. No running process holds the path in its command line either, so the reader is short-lived and lives outside the repo. Attribute it with handle-level tooling before deleting — do not re-grep this tree, it has already been ruled out.

**The recurrence is irregular, so re-measure rather than infer.** The gaps between touches were ~14 h (04/10 16:22 → 05/10 06:39), ~38 min (06:39 → 07:17), then **94 min of silence** (still 07:17:59 when re-read at 08:52, with no agent turn in between). That is a bursty, on-demand pattern, not a fixed interval and not a steady daemon. Two consequences: do not treat a single fresh mtime as proof of a running daemon, and do not treat a single stale one as proof of safety — the orphan was quiet at 08:52 and was being read hours earlier. Re-read the `-shm` mtime immediately before acting, and take a reading that is already stale as "no reader at this moment", not as clearance.

### Decoys: `vodrip.db` is not the database

The live data dir also holds a **`vodrip.db` that is 0 bytes** and referenced nowhere in the codebase — `grep vodrip.db` across `backend/` returns no matches. It sits *beside* the real archive rather than in a stale directory, which makes it the more dangerous of the four: a glob for `*.db` finds it, and it is the only one obviously empty. It is not a database and holds no rows. It is not an orphan predecessor either — it was never written to.

The live database in the same folder is 7,910,268,928 bytes with a 27 MB `-wal` that moves minute to minute. Never pick a file by name; pick it by size and write time.

```powershell
Get-ChildItem "H:\VOD.RIP-data\*.db","H:\VOD.RIP-data\*.db-wal","H:\VOD.RIP-data\*.db-shm" -EA SilentlyContinue | Sort-Object Length -Desc | ForEach-Object { "{0,-16} {1,14:0} bytes  {2:yyyy-MM-dd HH:mm}" -f $_.Name, $_.Length, $_.LastWriteTime }
```

Read-only, and it puts the decoy and the live archive in one view. Substitute the drive the resolver actually returned rather than assuming `H:`.

### Second disagreement: which drive wins for models

`best_model_cache_drive()` (`backend/services/disk_hygiene.py:286-305`) answers **`H:`** in practice. It is speed-first — fastest bus tier with >= 8 GB free, ties broken by free space — and H: is NVMe with more room than G:. The "Heavy project data lives OFF C:" section below documents **`G:`** for models.

**The code and that section currently disagree, and that section is not authoritative for which drive wins** — read the function, not the prose. Not resolved here: which drive should own model weights is a separate decision for the owner, not a documentation fix.

## Heavy project data lives OFF C: (learned 2026-08-15)

**C: is the system NVMe — never put heavy project artifacts there.** It had **13.2 GB free** when measured on 2026-10-04 (this number drifts; re-measure rather than quoting it) and the repo bloated to 18.7GB on C: (9GB `dist` + 9GB `_internal` + `build` + a stray CUDA-13 stack). Disk map:

- **G:** (NVMe, ~10 GB free on 2026-10-04) — `G:\VOD.RIP-models`, `G:\VOD.RIP-data`, `G:\vodrip-bench`, downloads
- **H:** (NVMe, ~109 GB free on 2026-10-04) — **the live `archive.db` is here**, plus frozen bundle installs `H:\VOD.RIP-build\dist\VOD-RIP` (build-install.ps1 default)
- **I:** (HDD, 4TB) — bulk/long-term storage

**Which drive a given artifact lands on is decided by code, not by this map.** `disk_hygiene.best_model_cache_drive()` and the auto tier inside `data_dir()` pick the fastest bus tier with enough free space, ties broken by free space — so with G: at ~10 GB and H: at ~109 GB, both answers land on **`H:`**. Models and the live database currently sit on `H:`; G: retains older copies (including the orphaned predecessors listed above). Do not hand-place a model or database on G: expecting the app to find it there, and do not read this map as authoritative for which drive wins — read the resolver.

Rules:

- Build outputs (`dist\`, `_internal\`, `build\`) are gitignored and regenerable — **delete them from the repo after `scripts/build-install.ps1` installs to H:**; do not leave ~18GB of build trees on C:.
- Model caches, ASR scratch, benchmark audio → the models root chosen by `disk_hygiene.best_model_cache_drive()` (currently `H:\VOD.RIP-models`); NOT `G:\Temp`, where pytest's session-end wipe deletes `vodrip-*` (`tempfile.gettempdir()` = `G:\Temp` on this box).
- **VOD archives and DBs → the live `archive.db` is on `H:`** (`H:\VOD.RIP-data`), resolved by the auto tier in `disk_hygiene.data_dir()`. The two files on `%APPDATA%` and `G:` are **orphaned predecessors** — see "The live archive.db lives on H:" above. Do not treat them as the archive.
- `vod-rip.spec` skips `cu13`/`*-cu13` nvidia packages (stack pinned to cu12) — keep it; a cu13 tree adds ~850MB to every bundle.
- Pagefile: `H:\pagefile.sys` 16GB fixed (same NVMe as C: so it mounts at boot).


## Worktrees: the root is `I:`, and every move is ledgered

**`scripts/worktree-roots.tsv` is the source of truth for this project. Read it
before touching anything worktree-shaped.** It is repo-scoped on purpose; the
shared portfolio manifest at `I:\!manager\worktree-roots.tsv` is another repo's
file and is left untouched.

**THE ROOT IS `I:/vod-rip-wt`, NOT `G:/vod-rip-wt`.** I got this wrong by
reading the shared manifest and not measuring, and it is worth recording why
the shared row is wrong for us:

- **`git worktree move` is SAME-DRIVE-ONLY.** Every registered VOD.RIP worktree
  is on `I:`. A root on `G:` would not make the migration slow, it would make
  it **IMPOSSIBLE** — git refuses a cross-drive move outright.
- **Free space, measured 2026-10-05:** C: 13.1 GB · G: 7.4 GB · H: 102.1 GB ·
  I: 49.0 GB. `G:` does not have room for the tree set plus growth.
- `archive/` is a SIBLING of `wip`/`unsure`/`done` under the same root, so it
  is on the same drive for free and a later move into `archive/` works.

**Reorganising worktrees reclaims ZERO bytes.** It is a reorganisation, not a
storage move. Measured: ~1.29 GiB across the worktrees, and it stays exactly
where it was. Do not present a migration as freeing space.

**Every move is ledgered, and every move is reversible.**
`docs/wt-migration-ledger.tsv` has one row per move: `lane, original_path,
state, new_path, sha, moved_utc`. Undo one with `scripts/wt-restore.sh --lane
<lane>`, undo all with `scripts/wt-restore.sh --all`. **Nothing in that ledger
is a deletion record.**

Measured 2026-10-05 from `git worktree list --porcelain`: **60 registered
worktrees = 1 primary + 47 under the root + 12 strays still in `I:/TEMP`.**
Before that pass it was 1 + 37 + 22; 10 junction-free lanes were migrated and
the total stayed at 60, which is the number that proves none was lost.
Per state: `wip` 6, `unsure` 9, `done` 30, `archive` 2.

- Each lane's state was **measured, not assumed**: `wip` = the branch has
  commits `main` lacks, `unsure` = merged-or-not but the tree is dirty,
  `done` = merged AND clean, `archive` = abandoned with a recorded reason.
- The **12 junctioned lanes are refused on purpose.** `wt-migrate.sh` exits 3
  and NO-OPs on them. `git worktree remove` destroyed a dependency tree in this
  project through exactly such a junction, so a junctioned tree is not moved
  either. They stay in `I:/TEMP`. Retiring them is the owner's call, not a
  script's.

### Never merge one of these branches wholesale

Six parked lanes hold commits `main` lacks, and the three-dot diff makes them
look valuable: `agent/ejs-remote-solver` (17 commits),
`agent/shorts-crashfix-review` (11), `agent/obsv` (9),
`agent/audio-only-both-sites` (3), `agent/clip-editor` (1),
`agent/flake-hunt` (1).

**They are STALE, and merging one would gut `main`.** The two-dot diff
(`git diff main <branch>`) is 77-157 files and the direction is overwhelmingly
DELETION of what `main` already has — `live_upcoming_backoff.py -205`,
`archive_db.py 881`, `archive_transcribe.py 675`,
`scripts/lib/worktree-roots.sh -372`, `docs/wt-migration-ledger.tsv -49`,
`AGENTS.md -181`. Their merge bases are old tips (8d4fe23c, 53643d57,
5848b5df, 27e9da74, bd346e6d, de3774e0).

Take the useful fragment **file by file** — cherry-pick the commit or port the
hunk. Never the branch. And measure "is this already in main" as
`git diff main <branch>`: an empty diff means the content IS in main and only
the history differs.

**Create lanes only through the chokepoint**, never `git worktree add <path>`
by hand:

```bash
bash scripts/wt-new.sh --project vod-rip --lane <name> --state wip|unsure|done|archive
```

Every refusal in that script is load-bearing. Each one exists because the
wrong thing was MEASURED to succeed, and `git` has no concept of a correct
worktree location, so the wrapper is the only choke point. A deleted guard is
a permanent hole, not a cleanup. `--selftest` is read-only outside its own
fixture and is the thing to run after touching it.

### An empty commit is not "committing early"

Measured: `git rev-list origin/main..HEAD` carried **four empty commits**, each
repeating the previous commit's message verbatim. That is a lane's
commit-early reflex firing on an already-clean tree — `git commit -F` with
nothing staged still creates a commit.

It is harmless, and it was deliberately **not** cleaned by rewriting shared
history: squashing `main` under other lanes that pull from it is destructive
for a cosmetic gain. The real cost is that a duplicate message reads as two
independent pieces of work when it is one.

<!-- STEADY-WATCHER -->
## Steady Watcher (local governor — OMP must read this)

This machine runs **Steady Watcher** (`python -m watcher` in `I:\!watcher`) so VOD.RIP, consultgpt, superharness, BrandOps, and any other heavy work can run **together**, including while the user plays League of Legends or Marvel Rivals.

Live status (always JSON 200): `http://127.0.0.1:47891/status`
Same payload on disk: `I:\!watcher\status\now.json`

- Heavy jobs are **slow and steady**, not stopped. Treat slowness as the governor, not a hang.
- If you must wait, `GET http://127.0.0.1:47891/wait?max_ms=250000` (pulses every 4:10, under 4:40) or `python -m watcher wait`.
- Do not kill/retry GPU or Chromium workers to "unstick" them — that cold-starts CUDA/Playwright.
- Skill: `.omp/skills/steady-watcher/SKILL.md`
<!-- /STEADY-WATCHER -->

## yt-dlp executes a REMOTE challenge solver (owner-authorised, 2026-10-05)

**This is the one place VOD.RIP downloads and executes code from the internet.** It is
enabled by a named env var, it is off by default in the code, and turning it back off is
one variable. Read this before touching `ytdlp_guard.sanitize_ytdlp_opts`.

### What it does and why it exists

YouTube hides its adaptive (audio-only) streams behind an **n-challenge** that can only
be answered by *executing JavaScript*. The installed yt-dlp (`2026.08.19`) vendors only
the `core` half of its solver — the `lib` half is **absent from the package** — so with
no remote component the challenge cannot be solved, **every audio-only itag (140/251)
drops out of the format list**, and `archive_ytdlp._AUDIO_ONLY_FORMAT_SPEC`
(`bestaudio/best[vcodec=none][acodec!=none]`) has nothing to match. The lane then
requeues, and before the `ce22f9e`/`f272355` guards it fell through to muxed itag 18 and
handed h264 video to a speech recogniser.

The option name, value, and default are read from the **installed package**
(`yt_dlp/options.py` `--remote-components`, `globals.py:supported_remote_components`),
not from memory: dest `remote_components`, values `ejs:github` / `ejs:npm`, **default
empty — no remote component is allowed by default.**

### The security consequence, stated plainly

Enabling this makes yt-dlp **download JavaScript from a remote source and execute it**,
in a local JS runtime (deno/node), while solving the challenge. That is remote code
execution by design, and enabling it is a **permanent trust grant in the config** — it
does not expire and it is not sandboxed beyond the runtime's own permissions.

The source is **`github.com/yt-dlp/ejs` release assets**. Two bounds make it narrower
than "run whatever GitHub serves": the URL is pinned to a version tag that yt-dlp itself
carries (`jsc/_builtin/vendor/_info.py:VERSION`), and the downloaded script is verified
against a **sha3-512 hash vendored inside the installed yt-dlp**, which yt-dlp refuses on
mismatch. So a tampered asset is rejected — but the trust is in the installed package's
manifest, and the package is part of the trust boundary.

### PROVEN WORKING against a real YouTube URL (2026-10-05)

Not "the knob is set" — an actual extract of `Vja1Z1eoQrM` (a real id from
the LIVE archive) through the app's own `guarded_youtube_dl` seam, with the
grant ON:

- 33 formats returned, **6 audio-only**, itags `599 600 249 250 140 251`
- the app's own selector `bestaudio/best[vcodec=none][acodec!=none]` chose
  **itag 251, `vcodec=none`, `acodec=opus`, 139.2 kbps** — no video
- pinned solver v0.8.0, `lib.min.js` sha3-512 `8420c259ad16e99c...`

Before: **0 of 10** real extracts offered any audio-only itag. The gap is
closed. A googlevideo URL carries the po_token, so a probe must print only
format_id / vcodec / acodec / tbr — never a URL.

### Why setting the knob to 0 is a REAL revert, not just "stop fetching"

`remote_components=[]` alone stops the FETCH and not the USE. From the
installed yt-dlp 2026.08.19, `_builtin/ejs.py`:

- `_iter_script_sources` (:259) yields PYPACKAGE -> CACHE -> BUILTIN -> WEB,
  so a cached entry outranks the vendored one;
- `_cached_source` (:277) reads the cache and NEVER consults
  `remote_components` — only `_web_release_source` (:291) checks it.

So a box that solved once would keep EXECUTING the cached script with the
knob at 0, and "I set it to 0" would be a false claim. That is why
`sanitize_ytdlp_opts` also PURGES the cache when disabled.

Measured end-to-end, not assumed: a real solve wrote
`<cachedir>/challenge-solver/lib.json` (157,701 bytes) and the disabled
path removed it. The path is right because `yt_dlp/cache.py::_get_root_dir`
returns the `cachedir` param UNCHANGED when the app sets it
(`ytdlp_hls.py:496`, `ytdlp_download.py:972`) and only appends
`yt-dlp` on the unset fallback. The purge covers BOTH `core.json` and
`lib.json`; in practice only `lib.json` is written, because the CORE half
is vendored locally so `_builtin_source` satisfies it first. The pair is
defensive against a yt-dlp that changes which half it fetches, and
`test_remote_challenge_solver.py` pins the list against the installed
yt-dlp's own `ScriptType` values.
### The knob

```
VODRIP_YT_EXECUTE_REMOTE_CHALLENGE_SOLVER=1
```

- The name is deliberately verbose: it says *execute*, so nobody enables it by accident.
- `1/true/yes/on` allows it. **`0/false/no/off` forbids it. UNSET MEANS ON since
  2026-10-31**: with the solver off, yt-dlp mints a muxed 360p URL whose `n=` is unsolved
  and the CDN answers 403, exactly like the hand-built InnerTube URL — so every preview
  click fell back to the window-HLS remux (measured: 18.3 s to `canplay` on a 98%-CPU
  box). With it on, the same tier answered 206 and the card arm measured 2 131 ms. The
  default is decided on that measurement; the revert below still restores the old
  behaviour exactly.
- Only `ejs:github` is granted. `ejs:npm` would pull npm packages at solve time (a
  second remote source) and is **not** enabled.

### ONE documented way to turn it off

```powershell
# set this to 0 and restart the app (deleting it is NOT a revert any more - unset is on)
$env:VODRIP_YT_EXECUTE_REMOTE_CHALLENGE_SOLVER='0'
```

This restores the **previous behaviour exactly**: no remote fetch, the n-challenge stays
unsolved, audio-only formats stay absent, and the transcription lane requeues instead of
downloading a video stream. It is a real revert, not a soft disable — `sanitize_ytdlp_opts`
*overwrites* `remote_components` with `[]` when off, so a caller cannot smuggle the grant
back in.

### Where it lives, and the audit trail

The grant is decided in **`services/ytdlp_guard.sanitize_ytdlp_opts`** — the function that
already decides `fetch_pot` — so it rides the single guarded egress seam
(`guarded_youtube_dl`) and cannot be bypassed by a caller. Do **not** move it into a
module that constructs `YoutubeDL` directly.

On startup, once per process, the module logs the resolved state: the component, the
pinned version, and the first 16 hex of the expected hash — that log line is the answer
to "did this box execute remote JS, and which bytes?".

`backend/tests/test_remote_challenge_solver.py` fails if the grant is ever dropped from
the effective opts at the seam. It asserts the **opts handed to a real `YoutubeDL`**,
not a constant, because the failure mode is a refactor silently un-solving the challenge.

## How To: Split-Runtime Release (FUTURE releases)

> **This is the release process for FUTURE releases — it is a documented target, NOT something to implement in this task.** No code, installer, or build changes are made to realize it here. Use the steps below when publishing the next release.

### Model

Ship the frozen app as a **small CPU-only base** plus a **separate, versioned GPU-ASR runtime archive** that the app installs/downloads on demand (optional, per the user's hardware).

- **Base installer** — small CPU build (no bundled NVIDIA stack): the web UI, orchestration, and CPU ASR paths (parakeet/sherpa-onnx CPU wheel) with NO GPU runtime/DLLs.
- **GPU-ASR runtime archive** — versioned `.7z`/`.zip` containing only the GPU runtime: the `sherpa-onnx==1.13.4+cuda12.cudnn9` CUDA wheel (bundled CUDA-enabled onnxruntime), the `nvidia-*cu12` DLLs from `backend/requirements-gpu.txt`, and the parakeet model — NOT pip-installed at runtime. Pinned to the app build.
- **Inno Setup** — optional component: a downloader/installer entry that fetches and extracts the GPU-ASR runtime in-app when the user opts in; absent from the base, never bundled.
- **CPU ASR stays** — the base is "CPU-only" w.r.t. NVIDIA/GPU only; it still ships CPU parakeet (sherpa-onnx CPU wheel). Do NOT claim "no ASR on CPU."

#### Current primitives in-tree (reuse these)
- ASR engine: **Parakeet Redux** (sherpa-onnx `nemo_transducer`; `Codyfederer/sherpa-onnx-nemo-parakeet-redux`, `archive_transcribe.py:1645`) — the ONLY engine; faster-whisper was removed (`backend/services/archive_transcribe.py`, `backend/requirements.txt`). **Swapped in 2026-10-04:** Redux is the 1.58-bit ternary re-quantisation of NVIDIA's `parakeet-tdt-0.6b-v3` — same architecture, same tokenizer, same 25 European languages, **397 MB on disk (encoder.onnx 327.9 + decoder 45.1 + joiner 24.1), and it is 4-bit, not ternary** — re-measured 2026-10-15 against the file: 193 `MatMulNBits` nodes, every one `bits=4/block_size=128`, 324.9 MB of initializers in a 327.9 MB encoder. The upstream tarball is 161 MB compressed and unpacks to exactly 397 MB, so this copy IS the published artifact. The "ternary / ~170 MB" figure that used to sit here belongs to the OPT-IN Photon accelerator, whose weights are `moondream/parakeet-redux` (`model.safetensors` 169.5 MB + tokenizer + `ternary.json`) — same base model, different engine. It beats the int8 original on the 25-language FLEURS aggregate (WER 10.56 vs 11.62) and on long-form TEDLIUM (2.51 vs 2.71), is slightly worse on English (6.55 vs 6.26), and is notably worse in background noise (9.04 vs 6.72) — the real cost of the swap on noisy Twitch/Kick VODs, accepted for the size and RSS win. Redis weights live inside `encoder.onnx` as `MatMulNBits` 4-bit blocks (no separate `.int8.onnx` file — that name means the model never resolves and every ASR job fails as "no model"). **The int8 sibling was REMOVED on 2026-10-15.** It was `H:\VOD.RIP-models\parakeet-models\sherpa-onnx-nemo-parakeet-tdt-0.6b-v3-int8` (639 MB), and it was the same base model (`parakeet-tdt-0.6b-v3`) in a second quantisation — not a runtime choice, only a revert path held by a constant, so it cost 639 MB to make one line change cheaper. `moondream/parakeet-redux` (170 MB, ternary) was re-fetched into the durable path `H:\VOD.RIP-models\photon-hf` at the same time, so the Photon accelerator still has its weights; `photon_asr.hf_home()` now answers that path directly. The status fields that reported the int8 (`int8_fallback_*`) are gone with it — a status surface describing a file that no longer exists is a lie, and this repo already has a test for that class (`test_env_knob_truthfulness`). The Photon VENV (5.3 GB, its own CUDA torch) is still NOT installed on this box, so Photon is unavailable until someone runs its installer.
- CPU: `sherpa-onnx>=1.13.0` (base). GPU: `backend/requirements-gpu.txt` → `sherpa-onnx==1.13.4+cuda12.cudnn9` + `nvidia-{cublas,cuda-runtime,cufft,curand,cudnn}-cu12`; `archive_transcribe._ensure_cuda_libs` exposes the DLL dirs.
- Existing release scripts: `scripts/sign-release.ps1` (Authenticode) and `scripts/build-install.ps1` (build+install to H:). A runtime-archive builder and a sha256-hashing step do NOT exist yet — entries below marked `[FUTURE]` are proposed, not yet written.

### Security / integrity invariants (non-negotiable)

1. **HTTPS only** — every download (base, runtime, Inno Setup component) is fetched over HTTPS, never plain HTTP.
2. **SHA-256 verification** — every artifact ships a signed `.sha256` manifest; the app verifies the download digest against the manifest before extraction/execution. Refuse on mismatch.
3. **Per-user writable runtime location** — the GPU-ASR runtime installs to a per-user writable path (e.g. `%LOCALAPPDATA%\VOD.RIP\runtime\<asr-version>\`), never `C:\Program Files`, so in-app install works without elevation.
4. **No `pip install` from the frozen app** — the frozen app MUST NOT shell out to `pip`/`uv` to install the runtime; it downloads the versioned runtime archive and extracts it, matching its own pinned ABI. (The runtime archive is built once, offline, during release.)
5. **Version pinning** — app build and runtime archive share one release version; the app requests exactly that version and validates it in the manifest.

### Release steps (concrete)

```bash
# 1. Build CPU base — no bundled NVIDIA stack, but CPU parakeet (sherpa-onnx CPU wheel) stays
pyinstaller vod-rip.spec            # CPU sherpa-onnx; NO +cuda wheel, NO nvidia-*cu12
# 2. [FUTURE] Build the GPU-ASR runtime archive from the SAME commit's pinned deps
scripts/build-gpu-runtime.ps1       # proposed: offline, install backend/requirements-gpu.txt wheels to a
                                    #   temp venv, bundle parakeet model + CUDA DLLs -> .7z
# 3. [FUTURE] Generate a SHA-256 manifest per artifact; sign with the existing Authenticode key
scripts/hash-artifacts.ps1          # proposed: writes *.sha256; reuse scripts/sign-release.ps1 cert/timestamp
# 4. Upload base + runtime archive + manifest to the HTTPS release endpoint
# 5. Inno Setup [FUTURE]: add the runtime as an optional component
#    (download + verify SHA-256 + extract to %LOCALAPPDATA%\VOD.RIP\runtime\<version>\)
```

### Release verification (runs BEFORE shipping)

- Fetch every artifact **over HTTPS** and assert `sha256 -c <artifact>.sha256` passes.
- From a **clean frozen CPU install** (no runtime present): confirm the base runs end-to-end with CPU parakeet (sherpa-onnx CPU wheel).
- Install the GPU-ASR runtime via the Inno Setup optional component; confirm it verifies the digest, extracts only to the per-user writable path, and enables GPU parakeet (sherpa-onnx +cuda) with no `pip` involved.
- Negative tests: tampered archive → manifest mismatch → install refused; missing runtime → base still works on CPU parakeet, no crash.



## Owner amendment — worker model routing (2026-10-25)

Agent/reviewer fallback (mandatory): free routes first; then DeepSeek V4.1 Flash through OpenCode Go 1–6 in order, then MiniMax M3.1 through provider `minimax` only. Group similar review tickets; after free reviewers exhaust, use one paid reviewer per distinct subject. Model quota never leaves a lane idle or blocked; reroute and keep other work moving. Full rules: `.agents/skills/task-resolver/references/model-routing.md`.

## Owner amendment — paid worker time budgets (2026-10-25)

Paid DeepSeek and MiniMax lanes use task-sized ceilings, not work quotas: allow at least 300 seconds to first output and 1,800 seconds wall time by default, longer for broader tasks. The live performance lease must outlast the wall ceiling plus cancellation/cleanup margin. If a heavy-process lease cannot cover a task, split the heavy work and continue non-heavy/independent items; never idle or mark the lane blocked for model/lease exhaustion. A timeout triggers route/liveness diagnosis and retry; it does not erase work or prove provider failure.

## Owner amendment — pane thread ceiling (2026-11-05)

The pane was measured at 33 processes / 661 threads / 2.28 GB RSS against a box at
86.6 % CPU with the interactive p95 at 3.7 s. Two rules, both enforced by a command:

- **Measure before and after any heavy run:** `py -3 scripts/pane-threads.py`.
  It measures THIS pane (nearest `omp.exe` ancestor), prints threads/proc and RSS,
  and exits 2 over any ceiling: 24 threads per process (runtime hosts allowed 90),
  320 threads total, 2.0 GB RSS.
- **Close what you opened:** `py -3 scripts/pane-threads.py --kill-orphans` after
  every falsifier/browser run. The managed Chromium is a daemon - releasing the last
  tab does not stop it, and it holds ~123-156 threads until killed.
- **At most two lanes at once.** Each lane is another `bun` process with its own
  runtime threads; five parallel lanes is what produced the 661.

Disk work is queued, not parallelised, when the target volume is already busy:
`I:` sat at queue 4 (>4 = saturated) while this pane held no handle on it, so the
rule there is "do not add concurrency to a saturated volume", not "add a queue".

## Heavy runs carry a ceiling (measured 2026-11-09)

The watcher DM'd this lane as the top pressure on the box (22.5% of the machine, `scheduler=1143ms
late>=250`) while the preview gate was running 24 arms of live video decode in one invisible Chromium (253 s
of sustained load, `scripts/verify-warm-instant.mjs`). Every heavy run goes through
`PYTHONPATH=I:/!watcher py -3 -m watcher run --cpu 40 -- <command>` (hard Job-Object CPU cap) and the gate
carries `--max-wall 300`, which cuts the run, names every arm it did not measure, and exits 3 — a cut run
is never GREEN. The suite gate stays per-slice (`py -3 scripts/suite-gate.py <slice>`), never whole-suite.
A cap is not an order to run: check `py -3 -m watcher perf` FIRST, and above **50% machine cpu** no browser
arm runs in this lane (measured 2026-11-09: the same 24-arm gate spread from 940 ms to 9898 ms across three
runs while ambient went 40.8% -> 59.7%, and a Kick arm with no mux in its path took 8213 ms — the outliers
track host load, not the code). The API matrix (session create, `/status`, poster byte range) answers most
questions and spends no decode.
Measure and discover from the PERSISTENT KERNEL, not with a shell per question. Measured 2026-11-09, two
samples 20 s apart: `watcher perf` read `CREATION COLD count=5 rate=50.00/s parent=bash.exe(<my tool
call's shell>)` and then `count=0 rate=0.00/s`; an in-process psutil sample that made zero shell calls saw
1.0 creations/s, every one parented in ANOTHER pane. A `bash` call per question is itself a process-creation
burst that the stutter census attributes to this lane. Use `bash` for real binaries and short fact
pipelines; use the kernel (`eval`) for reading, sampling and computing.

## A test file nobody runs is a test file that rots (measured 2026-11-10)

`backend/tests/test_asr_plan_oscillation.py` and `backend/tests/test_worker_lane_planner.py` both faked
`_claim_next_job` as `lambda: None` after `run_worker` began calling it with `exclude_ids=`. The worker
thread died with `TypeError` inside the thread, so **seven arms in the first file were red at HEAD** and
nobody saw it: a slice was a hand-typed file list, and nothing on any lane's path named those two files.
A gate you have to re-type is a gate that gets forgotten.

`scripts/suite-gate.py` carries **named slices** — `--slice transcribe|warm|search|chat|live|jobs`, glob
patterns resolved against `backend/tests`, and a slice that matches no file exits 2 instead of passing
vacuously (a silent empty run is the same defect one layer up). **The registry in that file is the only
list**: enumerate the slices by reading `SLICES` (`grep -n '^    "' scripts/suite-gate.py`), never from
memory — this paragraph is an example, and an example that gets quoted as the inventory is how a family
goes unrun.

A slice that does not exist yet is the defect, not a missing convenience (measured 2026-11-19: 285 of 521
test files matched no slice, including `test_twitch_live_refresh_resign.py` — the 263-line arm for the
LIVE-403 fix in `1b8cd935`). `chat` and `live` were added that day and proved by running them.

| edited surface | slice |
|---|---|
| `archive_transcribe.py`, `asr_runtime.py`, `photon_asr.py`, `worker_server.py`, `preview/warm*.py`, `preview/vod_head.py` | `--slice transcribe` (or `warm`) |
| chat sinks/ingest, the watchdog, the dedupe key | `--slice chat` |
| `preview/hls.py`, Twitch live/resign, segment retry, yt-dlp render pick | `--slice live` |
| the job claim/queue/gate family (`archive_jobs`, claim, liveness, gpu batching, supervisor, stall) | `--slice jobs` |

Before/after of the change that added the slice lines, both at `--cpu 10`, both exit 0:
`--slice chat` **217 passed / 0 failed in 187 s**, `--slice live` **324 passed / 0 failed in 86 s**.
A file list reconstructed from memory is forbidden.

### Assume the machine is 10x weaker, and declare the ceiling BEFORE the job (owner, 2026-11-12)

The owner's order, verbatim: *"UPDATE YOUR LOCAL AGENTS.md SO YOU STOP CAUSING PERFORMANCE DROPS ON THIS
COMPUTER. ASSUME THIS MACHINE IS 10x WEAKER THAN IT IS AND WRITE THE CODE THAT WAY: one heavy job at a time, a
declared ceiling in threads/MB/s/GiB measured BEFORE the job starts (not after it hurts), cache and resume so
nothing is redone, and no unbounded loop, fan-out or in-memory accumulation. THROTTLING IS THE WORST OF THE
APPROACHES: every preferable approach is a genuine optimization -- do less work, do it once, batch it, reuse it,
make it incremental, drop the duplicate -- and a cap only comes after the work itself got cheaper. A limit you
did not measure is not a limit."*

It arrived as a COMMIT-PRESSURE DM, and the culprit was **this lane's own run**:
`python.exe(35624) -m pytest tests/ -q -k "worker or supervisor or claim or reap or scratch"`, **1.25 GB of
private commit parked 270 s with no CPU progress**, at **90.8 % commit charge** while the owner was in a
`deadlock.exe` match holding 10.04 GB. Two separate violations, both mine:

1. **I ran raw `pytest` on a 30-file slice.** The project's own gate is
   `py -3 scripts/suite-gate.py --slice transcribe`, which runs every check under a declared ceiling
   (`scripts/lib/cage.py`, 12 %). A hand-typed `pytest -k` is exactly the "a gate you have to re-type is a gate
   that gets forgotten" failure the slice work above exists to end — and it has no ceiling at all.
2. **I ran the SAME heavy slice twice in one session** for a result I already had the shape of (12 failed /
   286 passed). The second run's information value was zero and its commit cost was 1.25 GB on a box at 90 %
   commit. A repeat of an unchanged question is waste, not verification (`extreme-optimization-audit`
   §"Reuse before re-running").

What this lane corrects, permanently:

- **A pytest invocation is a heavy job.** It goes through `scripts/suite-gate.py --slice <name>`, and the
  names come from reading `SLICES` in that file — the registry is quoted here as NO list, exactly because
  the previous sentence carried one and it was already one slice out of date by the time it was read;
  a file list reconstructed from memory is forbidden.
- **One heavy job at a time per lane, and never while the owner is in a match.** `py -3 -m watcher overview`
  names `GAME */state=match`; that is a stop-the-heavy-work signal (the WORK, not the lane: choose the cheap
  arms, or wait for the match window — the owner's own rule is optimize, never stop the objective).
- **A ceiling is declared before the run, in the command**, not discovered from a DM afterwards: the slice
  gate's `--cpu` is that declaration. A test run that needs 1.25 GB of private commit does not get to start
  silently on a box at 90 %.
- **Delete the duplicate, do not re-measure it.** If a question was already answered this session, cite the
  answer; re-running it to confirm what was not in doubt is the class the owner named.
- **Nothing accumulates unbounded**: no test that leaves its rows in the shared `archive.db` (the `assert 2 == 1`
  in `test_the_stop_signal_releases_every_row_this_pid_owns` was exactly that — another file's own-pid row made
  the pid-wide sweep return 2), no pool or cache without a size the receipt names.

### A RESUME THAT RESTARTS IS THE LOUDEST JOB ON THE BOX (2026-11-13)

A second STUTTER DM landed on the SAME tree (`worker_server.py` -> `services.archive_transcribe`) one day
after the first, at io 40.3 MB/s in 1 868.5 ops/s. The cost was not a new loop: it was **the resume log being
truncated by every retry**.

`_write_manifest_header` opened `whisper_manifest/*.jsonl` with `"w"`, so each attempt wrote the header and
destroyed the entries describing finished chunks. `_resume_plan` then answers `range(len(chunks))` (its
`if not (header and entries)` branch) and the job re-decodes the WHOLE file — measured on row
`transcribe-twitch-2923366615` at attempts=2 / progress 0.9: a 618 MB FLAC decoded from byte 0, 43 % of a core,
40 MB/s of disk read, for audio whose transcript was already 90 % written.

The rule for this repo, and for any state file this lane writes:

- **`open(path, "w")` on a file that records COMPLETED WORK is a data-loss bug.** Write the new state, replay
  what is still valid, and only then drop what the new plan invalidates. The manifest writer now keeps entries
  when chunks+model+engine match and drops them when the plan changed (stale entries describe chunk indices
  that no longer mean the same audio).
- **A resume path is proven by a test that asserts the WORK IS SKIPPED**, not by a test that the code runs.
  `tests/test_transcribe_fetch_resume.py::test_manifest_header_rewrite_keeps_completed_entries` asserts both
  the surviving entries and `missing == [2]`; its RED arm is the truncating writer.
- **Before calling a 40 MB/s read a "greedy fetch", do the pace math.** 508 MB of audio over 36 143 s is
  ~14 KB/s of media, so `-readrate 12` asks ~170 KB/s — the pull cannot be the culprit; a whole-file DECODE can.
  An unexplained read at the full size of an input is a re-do, not a rate.
- **State the ceiling, and state which process you measured.** The box's top consumer at the same minute was
  `ffmpeg.exe(156708)` at 487 % of one core (`libx264 -preset veryfast` under `I:\!gravador`), not this tree;
  the tree's number is the one in the DM's subject line, and the tree's biggest spend was the re-decode.

### A sweep is ONE `scandir` pass, and ops are a measurement axis (2026-11-11)

`iterdir()` + `is_dir()` + `stat()` is three syscalls on a directory entry Windows already
read; `glob()` re-reads the whole directory **per pattern**. Measured on THIS box against the
real roots: `preview_root()` (3 754 entries) cost **11 252 fs operations / 944.4 ms**, and one
`scandir` pass costs **11.4 ms** (83x, and `prog_head._dir_usage` already made that change for
the same reason); the whole `sweep_orphaned_temps` shape over the real dirs went **437.0 ms ->
17.2 ms** (25x) once seven `glob()` calls became single passes. This is the shape behind the
watcher's "io 0.2 MB/s at 31 773 ops/s, 0 KB/op" DM (dm-04c2ace6): **zero bytes moved, tens of
thousands of metadata operations** — invisible to a bytes-only instrument, which is why
`background_server._log_tick_cost` and `_measured_pass` now also print **ops/s and KB per op**.
Any reaper, census or budget walk reports BOTH axes, or it cannot answer its own DM.

### Paid cases under the same order (2026-11-11 -> 2026-11-16)

The order under "Assume the machine is 10x weaker" above is the rule; this is the measured evidence
that made each of its four bullets concrete, and the numbers are in `runs/TC-20261027-preview-3s.md` §80:

- **One heavy job at a time, with the ceiling named in the command.** A full coverage run, a suite slice
  and a `vite build` never overlap in this lane. The cap is declared BEFORE launch
  (`PYTHONPATH=I:/!watcher python -m watcher run --cpu 20 -- <cmd>`), and a cap on the PRODUCT'S work
  (download threads, playlist read-rate, thread pools) is FORBIDDEN - the cap bounds MY job, never what
  the app can do for the owner.
- **Optimize first, cap last.** Do less work, do it once, batch it, reuse it, make it incremental, drop
  the duplicate. Measured example: the dev stack's `/api/exit` reload respawns `archive_transcribe
  --once`, which re-reads 1.65 GB of torch+panns+parakeet before its first inference (44 reloads in one
  session = ~72 GB). Anything that adds a reload has to say what it buys.
- **Cache and resume so nothing is redone.** A measurement is keyed by the CONTENT of its inputs plus the
  parameters that can change the answer, and it reports `MISS` or `CACHE HIT` per run. A sweep runs only
  the NEW combinations. An expensive fixture is session-scoped, never rebuilt per test.
- **No unbounded loop, fan-out, queue or in-memory accumulation.** Every loop carries a deadline or a
  stop event; every batch is sized; every list a job grows is bounded or streamed. Measured cost of
  getting this wrong: a background sweep inside a `--cpu 40` Job Object still put 20.5 MB/s of IO on a
  saturated volume - a CPU cap is not an IO cap, so an IO job gets its own duty cycle at the source.
- **A process OVER its declared ceiling while SUSPENDED has no consumer: release it** (commit DM
  dm-516d5b28ec39dad05020, 2026-11-11). `run.py` was parked by the gaming-mood governor holding
  **2.33 GB private / 181 threads** at 82.1 % box commit, while its own `services.memory_ceiling` sampler
  printed `private commit 2504 MB is over the declared 900 MB ceiling` every 60 s. Killed it; the supervisor
  respawned the API at **821 MB**, which held 822 → 866 MB over 120 s idle. The number was never the missing
  half - the sampler had it - so a ceiling DM is answered by RELEASING the reservation and then naming what
  grew, not by re-declaring the ceiling.
- **A latency number measured under this load is the QUEUE, not the product.** Before trusting a failing
  arm, read `py -3 -m watcher perf` and the gate's own `host at measurement` line; above 50 % machine CPU
  no browser arm runs, and the governor's `mood=emergency`/`crit` window makes the run CLASS-INVALID.
  Measured twice today: `vod` reported 3 856 ms in a crit window and 1 676 ms on the same code once the
  UI was rebuilt and the host class improved.
- **A cap on the WORK's shape beats a cap on its speed, and it belongs where the work is admitted**
  (`archive_transcribe._LONG_ROW_SEC`, measured 2026-11-11: the drain held two 9-hour Twitch rows at
  once - 25.5 MB/s at 790 ops/s, dm-ccc0c9c31d3188fef289 - and now admits one long row at a time while a
  short row still shares the other lane). Same day, the other half of the same lesson: the dev API
  (`run.py`) declares **<= 900 MB private commit** and `/api/health` now reports `mem_private_mb`,
  `mem_rss_mb` and `threads` so a watcher DM and this repo quote ONE number: boot 652 MB / 80 threads,
  long session 1 122 MB / 138 threads (dm-7d1b088e5db6ced36bf4). A limit nobody can read back is not a
  limit.

- **A background ENCODE is one at a time and one thread, and its "cheaper" arm is measured in BYTES
  first** (stutter DM `dm-da03c92a02dc781b7486`, measured 2026-11-11). `archive_transcribe`'s audio join
  (`_finalize_fetch_parts`) re-encodes FLAC parts that are ALREADY FLAC on disk. Two rows could reach it at
  once - the fetch lock is per OUTDIR and `_LONG_ROW_SEC` only separates long from long - and the box read
  `cpu.saturated 94.8 %`, `io 25.5 MB/s` in `437 ops/s` of 58 KB writes while the owner's desktop stalled.
  It now holds `_AUDIO_JOIN_LOCK` and spawns `-threads 1` (`backend/tests/test_audio_join_is_serial.py`
  proves the lock is held during the child and a second join waits). `-compression_level 0` was the
  obvious "faster" arm and the A/B REJECTED it: 5.25 MB against 4.75 MB on 4 min of pink noise (+11 % of
  exactly the IO ops the DM accuses) for 0.05 s of wall time. On a disk-pressure episode, count BYTES,
  not just CPU.
- **A busy box is attributed by the PID, and the tenant is told with numbers** (measured 2026-11-12).
  Both owner-surface gates ran at 84 → 99.8 % box CPU and neither could boot the app inside 60 s
  (`vod`, `video`, `clip` all `GAP`; `VERDICT: no arm could be attempted - instrument fault`). The
  queue was NOT this lane: `psutil` deltas over 3 s named `ffmpeg.exe(35176)` at **2.82 cores on a
  73 000-byte input** (parent `H:\!gravador\tools\sem-janela.py`, argv `-t 0` on an infinite
  `anullsrc` inside a `concat` - a loop, not a slow encode) and `ffmpeg.exe(18912)` at 1.07 cores
  (parent `tools/nsfw/quadros.py`, unbounded per-item loop at default priority). `watcher perf` is
  not available as a module in this tree; the command that answers "which process" is a
  `cpu_times` delta loop, and its output goes to the owning lane as a DM with the pid, the argv and
  the input SIZE - a 73 KB input burning 2.8 cores is self-evidently a loop. Never re-tune this
  lane's ceilings to compensate for another lane's uncaged job; name the tenant instead.
- **The build the gate measures must be the build you changed.** `ui=built ... STALE by Ns` in a gate
  report means every number in it describes the PREVIOUS build: `npm run build-copy` first (and note that
  `npm run` cannot be launched through the `watcher run` wrapper here - `CreateProcessW failed err=2`;
  call `node node_modules/vite/bin/vite.js build` and the copy step directly).

## Otimizar de forma extrema, NUNCA capar o recurso (ordem do dono, 2026-11-15)

Verbatim: *"preferimos otimizar de forma extrema nossa pipeline (sem perder qualidade ou melhorando a
qualidade ou precisao) do que simplesmente fazer um hard cap pra recurso."*

A ordem corrige o reflexo mais frequente desta casa. Um cap é a resposta que parece engenharia e não é:
`--jobs 1`, `max_workers=1`, um `sleep` entre lotes, um limite de conexões, um `-threads N`, um
`limit`/`page_size` menor, um timeout maior onde o certo é não esperar. Todos deixam o trabalho MAIS
LENTO sem fazer o trabalho MENOS — o produto entrega menos pelo mesmo custo de máquina. O que a ordem
exige é o contrário: **fazer menos trabalho, fazê-lo uma vez, em lote, reusar, tornar incremental,
remover a duplicata** (`AGENTS.md` raiz, "Assume the machine is 10x weaker": *"Throttling is the WORST of
the approaches"*).

O critério de aceitação é duplo e não é negociável:

1. **A qualidade não cai.** Se a alternativa "mais rápida" perde bytes, perde linhas de transcrição,
   perde resolução, perde um formato de variante, ela é REJEITADA e o A/B que a rejeitou é registrado
   (medido 2026-11-11: `-compression_level 0` parecia mais rápido e custava +11 % de bytes de IO;
   rejeitado). Ganho que degrada a saída é troca, não otimização.
2. **O custo medido CAI.** Um cap que não mediu nada não é uma decisão, é uma suposição. Antes/depois com
   o instrumento, no mesmo workload, e o número escrito ao lado da mudança.

**Onde um cap HOJE existe, ele é uma dívida com nome.** A lista é auditável por busca e cada ocorrência
ou vira otimização real, ou carrega a razão medida de por que o limite é físico (o limite do provider, não
o nosso), escrita ao lado. Classes a caçar:

| forma | o que ela esconde | a pergunta que a substitui |
|---|---|---|
| `max_workers`, `ThreadPoolExecutor(N)`, `--jobs N` | fan-out caro por unidade | o trabalho interno da unidade pode ser feito uma vez e compartilhado? |
| `time.sleep(...)` entre itens/lotes | cadência como substituto de cache | o item já foi feito? existe resume/delta? |
| `semaphore`, `RLock`, fila serial | contenção sob a seção crítica | a seção crítica pode ser menor, ou o estado pode ser por-chave? |
| `timeout`/`limit`/`page_size` menor | espera que nunca acaba | por que a chamada é lenta? cache, batch, ou paralelismo real dentro do provider? |
| `-threads`, `-compression_level`, bitrate | CPU/IO por unidade | o trabalho é duplicado? o encode é necessário? |
| retry com backoff longo | falha tratada como lentidão | a falha é terminal? (cap não conserta um 404) |

**Um cap só é legítimo quando o limite é do OUTRO lado** — o provider impõe o rate, o disco tem a
capacidade, o formato exige. Nesse caso ele é documentado com o número do outro lado, e a otimização
acontece ACIMA dele: cache, resume, delta, batch. E o cap do PRÓPRIO job do agente (`watcher run --cpu
N`) continua obrigatório — ele protege a sessão do dono do custo do agente, não faz o produto entregar
menos.

## An ops/s spike is not a disk queue — compare the process with the volume (2026-11-16)

The watcher accused this backend (`python.exe run.py`) of being the tree's top pressure with `io 0.3MB/s,
30092 ops/s, disk 70.233ms per op`. Re-measuring showed the opposite of what that sentence suggests, and
the difference is a reading rule:

- **process vs volume, same window**: `Process.io_counters()` reported 376 read ops/s and 2.38 MB/s
  while `psutil.disk_io_counters()` for the whole volume reported 152 ops/s, 4.17 MB/s and **4 ms busy
  per second (0.4%)**. The process was not waiting on the disk — its number passed through cache.
- **a 2-byte op is a syscall, not IO**: sampled at 0.5 s, the bursts reached 2.35 M read ops/s moving
  5 MB/s. Windows `IO_COUNTERS` counts pipe and socket reads, so an HTTP server reading its sockets
  appears as millions of "read ops" without touching the volume.
- **the machine's own stall log says where it hurt**: every stall retained by `python -m watcher perf`
  read `disk=0ms`, and the worst one (1425 ms) was attributed to a different pid. The dominant term at
  that moment was commit at 78 % of the limit, held by a 22.49 GB `bun.exe` — another process, not this
  tree.

**The rule**: before accepting OR refuting an IO accusation, run both halves in the same window —
`Process(pid).io_counters()` and `psutil.disk_io_counters()` — and compare the process's `read_ops/s`
with the volume's. If the process reads far faster than the volume delivers, it is reading cache/pipes
and **the disk is not the culprit**. Neither a cap nor throttling fixes that: it is a server doing its
job.

**The rule that follows**: a background refresh that is FAILING must not be retried on the tick.
Measured in this repo: 11 011 `playlist_refresh result=failed` lines (one session alone accounted for
3 369), because a failing cache entry never updates, so its age only grows and the 5 s tick tries again —
forever. `hls.py` now stamps the failure and skips the session for `LIVE_REFRESH_FAIL_BACKOFF_SEC`
(120 s), with `tmp/probe_keepwarm_backoff.py` proving all three arms (fail stamps and skips; success
clears and warms; expiry retries again).

## Uma constante re-derivada dentro do loop é o defeito, não o loop (medido 2026-11-16)

Duas DMs de stutter, vinte minutos de diferença, o MESMO formato de defeito neste repo — e o segundo
só apareceu porque o primeiro foi tratado como instância e não como classe:

| instância | onde | custo medido | cura |
|---|---|---|---|
| `dedupe_view()` por stream | `archive_kick._ingest_one` | **4 898 ms** por chamada (23 097 vídeos), ×20 por canal | índice de cobertura + uma view por lote (`3f030f54`) |
| `shutil.which` por download | `_find_js_runtime` / `_find_ffmpeg` via `_build_ydl_opts` | **26,9 ms** por opts build (ffmpeg 11,85 + deno 9,67 + node 5,35), 20 379 ops/s a 286 B/op | `_locate_cached` (`66ae502a`) |

**A regra**: resolver uma CONSTANTE de ambiente — um caminho de binário, uma view de schema, um handle
de modelo, uma lista de canais — **uma vez por processo ou por lote**, nunca por item. A constante é
função de PATH, do disco e do schema; nada disso muda entre dois itens de um mesmo loop, então pagá-la
N vezes é trabalho inventado, e o custo aparece como I/O de arquivo pequeno (uma `stat` por op) no
processo interativo.

- **Onde procurar primeiro**: qualquer função chamada de dentro de um `for`/listcomp que faça
  `shutil.which`, `os.path.exists`, um `SELECT ... GROUP BY` sobre a tabela inteira, um `yaml/json.load`
  de um arquivo fixo, ou um `Path(...).rglob`. Cada uma dessas é uma resposta que não muda.
- **A armadilha do cache**: um positivo dura o processo; um NEGATIVO precisa de TTL (`_RUNTIME_MISS_TTL_S`
  = 60 s aqui), senão uma instalação que chega no meio da sessão nunca é vista.
- **O falsificador é um contador de chamadas**, não um cronômetro: `backend/tests/test_ytdlp_locator_cache.py`
  (50 chamadas → 1 probe, chaves por engine, e o braço negativo — resposta trocada no disco é apanhada
  depois do TTL) e `backend/tests/test_archive_kick_dedupe_batch.py` (uma view por lote de 20). O braço
  RED foi medido: com `_locate_cached` curtocircuitado o contador dá **50** e o teste falha.
- **Um cache que vaza entre testes é um segundo defeito**: o cache é global ao processo por desenho, e
  um `C:\ffmpeg\bin` falso deixado por um teste quebrou um teste de settings não relacionado com
  `'NoneType' object is not subscriptable` — por isso `teardown_function` limpa os dois dicionários.

## The measurement tab is a stutter you armed, and the floor is the number (owner order 2026-11-19)

Three stutter DMs landed on this project's API in one session (`dm-7995b89d`, `dm-195f9cd3`,
`dm-005fdee5`). Every one resolved the same way: a client **this lane** was driving — a relay
browser tab, a curl ladder, a probe — made the API the top IO actor, and the API was then accused of
its own peak.

Measured 2026-11-19 on `python.exe(50304)` (`run.py`, :7897), psutil `io_counters()`, one pid, one box:

| state | read | write | ops/s |
|---|---|---|---|
| relay tab `watch` on dead `:5173` open | 10.75 MB/s | 2.05 MB/s | 2 430 |
| worst per-second tick | — | — | **960 920** |
| tab closed | **1.06 MB/s** | 0.87 MB/s | **245** |

The tell was 0 CPU seconds on all 148 threads while IO spiked: a hot loop cannot do that, a retrying
client can.

- **Close a probe tab in the same turn it stops being needed.** A tab on a port known to be dead
  (`:5173` with `dev-all.mjs` not listening) retries forever and every retry is a request into the
  API behind it.
- **Drive `:7897`** — the built surface the owner actually clicks. `:5173` only when
  `node scripts/dev-all.mjs` is confirmed listening.
- **Report the FLOOR, never the peak.** A rate quoted while the lane's own browser and curl ladder
  are running is a measurement of the measurement.
- **`ceiling = NONE PROVED IN ARGV` on the dev API is correct and there is nothing to fix**: it is a
  long-lived service, not a job. A Job Object cap on it would make the owner's own clicks slower.
  The levers are: do not drive it from a probe loop, and do not leave a tab polling it.

<!-- REVIVAL:WORKFLOW:START -->
## Universal Problem-Handling Workflow (All Models: Small -> Frontier)

Follow this exact decision tree on **every** user message before touching code:

1. **Classify the Request First (pick ONE primary type):**
   - **Question / Explanation** (*"how does X work?", "why did Y happen?"*) -> Read `features/INDEX.md` first, then jump directly to the named owning `file:line`. Never scan the whole repo blindly.
   - **Proposal / Design / Trade-off** -> Read `features/INDEX.md` + `benchmarks/budgets.json` + `benchmarks/sliders.json`. State current behavior, target shape, blast radius, and metric impact before writing code.
   - **Bug / Defect / Regression** -> Check `features/INDEX.md` (inputs/outputs & interlinks) + `harness/angulos.tsv` + `codeintel trace` / runtime logs. Reproduce with a failing RED test or offline twin in `harness/twins/` **before** editing.
   - **Feature / Improvement** -> Check `features/INDEX.md` + `revival/COMMANDS.md` + `benchmarks/budgets.json`. Plan the smallest vertical slice (`<=400` LOC), isolate in a git worktree, wire into real entrypoints (zero unwired ghosts).
   - **Performance / Slow Loop / Refactor** -> Run `codeintel health` + `codeintel trace` + `benchmarks/budgets.json` + `revival/FRICTION.json`. Measure BEFORE on the real target, optimize, prove AFTER on the same instrument.

2. **Mandatory Fast-Lookup Order (Save Tokens, Prevent Drift):**
   1. `features/INDEX.md` — macro architecture, inputs, outputs, and feature interlinks.
   2. `revival/COMMANDS.md` — verified build, fast-test (`<15s`), offline twin, and gate commands.
   3. `benchmarks/budgets.json` — required metrics & ceilings (basic -> E2E) that MUST NOT regress.
   4. `harness/angulos.tsv` & `harness/twins/` — falsifiers and offline replayable twins.
   5. `revival/GOAL.json` & `revival/MILESTONES.json` — durable multi-day goal and active wave.

3. **Execution & Landing Contract (Non-Negotiable):**
   - Never guess runtime behavior from reading code alone; prove with a runnable command + RED/GREEN arm.
   - Work in an isolated git worktree for non-trivial edits; snapshot with `git_checkpoint.py` before drastic refactors.
   - Run the project gate (which runs **metric budgets**, **blast-radius checks**, and **`feature_map_sync.py --gate`**) before claiming done.
   - Never leave `AGENTS.md` or `features/INDEX.md` stale after adding/renaming a macro feature.
<!-- REVIVAL:WORKFLOW:END -->

<!-- REVIVAL:FEATURES:START -->
## Macro Feature Map (Gate-Synced — Details in `features/INDEX.md`)

| Feature | Files | Inputs -> Outputs | Interlinks |
|---|---:|---|---|
| `backend` | 826 | CLI args / stdin, Environment variables / config -> HTTP / JSON responses, IPC / UI state updates | runs, scripts, src |
| `e2e` | 14 | Environment variables / config -> Structured stdout / logs | backend, runs, src |
| `root-entrypoints` | 3 | CLI args / stdin, Environment variables / config -> HTTP / JSON responses, Persisted files / DB state | backend, runs, scripts |
| `runs` | 38 | CLI args / stdin, Environment variables / config -> Persisted files / DB state, Structured stdout / logs | backend, scripts, src |
| `scripts` | 164 | CLI args / stdin, Environment variables / config -> HTTP / JSON responses, Persisted files / DB state | backend, runs, src |
| `src` | 135 | IPC / WebSocket events -> IPC / UI state updates | backend, runs, src/components |
| `src/components` | 94 | HTTP / API requests -> HTTP / JSON responses | backend, runs, src |
| `src/hooks` | 18 | Caller arguments / internal API -> Structured stdout / logs | backend, runs, scripts |
| `src/lib` | 13 | Caller arguments / internal API -> Return values / side effects | backend, runs, src |
| `src/panels` | 6 | Caller arguments / internal API -> Return values / side effects | backend, runs, scripts |
| `src/styles` | 1 | Caller arguments / internal API -> Return values / side effects | src |
| `src/utils` | 2 | Caller arguments / internal API -> Return values / side effects | runs, state |
| `state` | 3 | CLI args / stdin -> Persisted files / DB state, Structured stdout / logs | runs, scripts |
| `tools` | 7 | CLI args / stdin, Environment variables / config -> Persisted files / DB state, Structured stdout / logs | backend, runs, scripts |
| `vendor` | 62 | IPC / WebSocket events -> IPC / UI state updates | backend, runs, scripts |

Full macro contracts, verify commands, and file ownership live in `features/INDEX.md` and `features/features.json` (enforced on every gate by `feature_map_sync.py --gate`).
<!-- REVIVAL:FEATURES:END -->

## A one-core index still needs a declared ceiling (measured 2026-11-27)

`codeintel index .` on this tree: 1229 files, 336 MB RSS, and `python -m watcher profile <pid>`
read **99.7 % of ONE core = 5.0 % of this 20-core box**, disk_lat 0.3 ms, while the stutter
census named that same pid as the top actor in a `tick-gap`/`not-scheduled` window — its rank
was a queue position inside a stalled tick, not a rate charged to the process.

- A background job this lane starts declares its ceiling BEFORE it starts, as a number:
  `python -m watcher run --cpu 40 -- codeintel index .` puts it in a Windows Job Object with
  a hard cap its children inherit and returns the child's own exit code. `heavy-lock.mjs`
  serialises heavy jobs (one at a time) and is the second half of the same contract: a lock
  without a CPU number still lets one job own the machine.
- A census row whose signals are `tick-gap`/`not-scheduled` is REFUTED with `watcher profile
  <pid>`, never accepted as a finding, and never answered with a throttled rerun of the work
  that did not cause it.
- A run holding a write lease (the indexer names its lease and pid in its own log) is not
  killed mid-flight to install a cap: it finishes, and the NEXT run carries the number.
- **`--cpu N` is N % of the MACHINE, not of one core** (`watcher/jobs.py::set_cpu_rate`:
  "0 disables, 10000 = 100% of the machine, 5800 = 58%"; `watcher/launcher.py`:
  `rate = int(cpu_pct * 100)`). A `watcher profile` reading is **per ONE core**, so convert
  before comparing: `cores * 100 / os.cpu_count()` = % of the machine. Measured 2026-11-27:
  `--cpu 40` on a 20-logical box allows 8.0 cores, and the index read 0.44-1.03 cores =
  **2.2-5.1 % of the machine = 6-13 % of its own allowance** — the cap was in force and never
  approached; the job is single-core, which is why the cap cannot be the lever.
- **Declare both halves of the same window: cores AND MB/s.** A CPU cap bounds no bytes —
  `--io very-low` is IO *priority* (`NtSetInformationProcess(ProcessIoPriority)`), not a rate.
  Same 10.0 s window, index graph phase: 0.44 cores (2.2 % of machine), read 0.03 MB/s,
  write 0.24 MB/s, working set **1571 MB** — the cost worth declaring there is memory.

### A GPU reading is a client list, never a rate (measured 2026-11-27)

- `nvidia-smi --query-compute-apps=pid,used_memory` prints `[N/A]` for **all 16** clients on this
  box, and `nvmlDeviceGetComputeRunningProcesses` returns `used=None` for every one of the 8
  graphics clients: per-process VRAM is **unmeasurable on this driver**, by two independent
  readers. Client-list membership proves a CUDA context exists, not that it is burning the card.
- Record GPU work as **CANNOT-MEASURE per process**, with the card total beside it
  (`utilization.gpu`, `memory.used`), the way the governor already refuses:
  `_complain_vram_holders` journals `vram_pressure_unattributed … all bytes-unreported` and DMs
  nobody.
- **A utilisation sample is a window, not a state.** Measured: 89-90 % during my own embedding
  batches, 5 % / 12 % / 20 % in reads minutes later on the same box. Quote the window with the
  number, or the next reader inherits a false load.
