# STUTTER dm-07f45de084a715ea6f5a — the 154 MB/s was three pulls; the current 128 MB/s is not mine

Measured 2026-11-10 05:5x–06:2xZ on this box (20 logical cores, 47.7 GB RAM).

## 1. The accused tree, measured

`python.exe(42512)` = `backend/worker_server.py`, tree of 10 processes:

| pid | what | cpu | read | written |
|---|---|---|---|---|
| 42512 | `worker_server.py` (supervisor) | 0.0 % | 461.4 MB | 1.4 MB |
| 58300 | `-m services.archive_transcribe --once --poll-interval 2` | 0.0 % | 753.6 MB | 1 016.8 MB |
| 39564 | ffmpeg pull (twitch, `-readrate 1x`) | 0.0 % | 0.0 MB | 292.8 MB |
| 50632 | ffmpeg pull (kick, `-readrate 12`) | 0.0 % | 0.1 MB | 193.7 MB |
| 9044 | ffmpeg pull (twitch) | 0.0 % | 0.1 MB | 176.7 MB |
| 5 × conhost | inherited consoles | 0.0 % | — | — |

**Three concurrent pulls** is the io shape: `_PULL_LANES = 3`
(`backend/services/archive_transcribe.py:1385`), the look-ahead drain writing
audio into `G:\Temp` — the same volume as the archive DB and the Chrome
profile. `-threads 1` was already set on every ffmpeg and the children already
run `BELOW_NORMAL`, so the remaining lever was the fan-out, not the codec.

## 2. Fix at the source (commit `6703063c`)

1. **`_PULL_LANES` 3 → 2** (`archive_transcribe.py:1385`). The third lane was
   only insurance for a lane that was aborting; two 12x lanes already fill the
   link it saturates at (~24x), and each still runs 12x above the 1x stall
   floor, so a sharing lane is never judged stalled. **Declared ceiling: peak
   device io a full queue may ask for is 2/3 of the measured episode.**
2. **`_reap_stale_transcribe_dirs()`** (`archive_transcribe.py`, wired beside
   `_reap_stale_shard_dirs()` in the worker boot path). The old reaper globbed
   only `vodrip-shards-*`; the pull dirs `vodrip-transcribe-*` were never
   collected. Disposal is by the `.owner` pid that `_mark_scratch_owner`
   already writes: dead pid = orphan, live pid = never touched, no marker = kept
   until 6 h old.

## 3. Before / after, same instrument

| | before | after |
|---|---|---|
| pull lanes | 3 | 2 |
| `vodrip-transcribe-*` dirs under `G:\Temp` | 100+ | 11 |
| bytes in them | 5.7 GB | 1.4 GB |
| `G:` free | 45.2 GB | **47.5 GB** |
| worker supervisor | pid 42512 (old code) | restarted; respawn owned by the API tick |

The work still lands: the queue rows are untouched, partials are still resumed
by `_fetch_resume_offset`, and nothing was deleted that a live pid owned.

## 4. The CURRENT 128 MB/s is not this tree — and it is now caged

`watcher perf` at 06:0xZ put 128.29 MB/s on `python.exe(8640)` and 128.41 MB/s
on its child `ffmpeg(57840)`: the corpus scanner
`tools/nsfw/quadros.py` in `H:\!gravador`, reading 6.7 GB of corpus and pushing
3.7 GB of raw frames into a pipe — **launched uncaged**, the exact violation of
the cage-at-launch rule.

Two things done here instead of a claim:

- **per-file resume** in `quadros.py` (`--json` is now the cache: it is
  rewritten after every file, so a restart skips what is already measured —
  measured 5 of 26 reused after the restart, 21 remaining);
- **relaunched under the cage**: `python -m watcher run --cpu 40 -- python
  tools/nsfw/quadros.py …`, hidden (`CREATE_NO_WINDOW`), pid 58776, measured at
  8.5 % of the 20-core box (1.69 cores), inside its 40 % cap.

At 06:2xZ the box's own top CPU consumers were the owner's recorder pipeline —
`ffmpeg(16808)` at 319 % writing `I:\!gravador\melissa-85615677\2026-11-10`,
`pythonw(45360)` `separar.py` at 96 %, a second scanner `python(45844)` in
`--modo rapido` — none of them this repo's tree. The transcribe tree has no live
child now (supervisor restarted, queue empty at the last check).

## 5. What this receipt does NOT prove

The episode's 154.2 MB/s was retained only while the signals were live; the
after-number for pull lanes is the DECLARED ceiling plus the reaper's measured
reclaim, not a re-measured 3-lane-vs-2-lane io peak, because no pull was in
flight when the change landed. The next pull batch is the measurement that
closes it: `python -m watcher perf` names the tree, and two ffmpeg children
instead of three is the pass/fail.

## 6. The retro it asked for: the tool now refuses to run uncaged (`H:\!gravador` 89a3a8c)

The AGENTS.md rule ("cage the job at LAUNCH") already existed; the defect was
that nothing enforced it at the tool. `quadros.py:main()` now asks
`watcher.herdr_notify.ceiling_for_pid(os.getpid())` and exits 1 unless the
ancestry carries the positive verdict `watcher run --cpu <N> by <who>`.

**The first version of that guard was itself broken, and the arm caught it.**
The negative answer ("NONE PROVED IN ARGV … none carries `-m watcher run --cpu
N`") SPELLS OUT the phrase it is denying, so a substring test passed a bare
launch — measured here: the uncaged arm ran all 26 files (314 s, the exact cost
this receipt is about). The fix matches the positive shape
(`r"watcher run --cpu \d+ by "`), and both arms are now proven:

| arm | command | result |
|---|---|---|
| bare | `py -3 tools/nsfw/quadros.py --limite 1 …` | rc=1, prints the exact caged command |
| caged | `py -3 -m watcher run --cpu 40 -- py -3 tools/nsfw/quadros.py --limite 1 …` | runs, child exit 0 |

Lesson (the level it generalises at): **a guard whose pass condition is a
substring of prose will pass on the prose that denies it.** Every self-cage
check must match the POSITIVE verdict shape, and the refusing arm must be
watched failing before it is trusted.

---

# DM dm-44da8bd4af959ebbdab2 / dm-1f3111cf79ba3bd9d253 — the 33.6/62.8 MB/s tree, attributed per call site, and the FTS merge that cost 0.9 GB a job

Measured 2026-11-10 05:50-07:30 local on this box (20 logical cores, 47.7 GB
RAM). Accused tree: `python.exe(57648)` = `backend/worker_server.py` **plus**
its `-m services.archive_transcribe --once --poll-interval 2` child
(`48376`, then `41892` after the 07:16 respawn) and the ffmpeg pull grandchildren.

## 1. First measurement — the tree, from its own counters

`GetProcessIoCounters` via psutil (the meter the watcher uses), earliest sample:

| pid | what | lifetime read | lifetime written | read ops |
|---|---|---|---|---|
| 57648 | `worker_server.py` (supervisor) | 361.9 MB at the tick, 2.9 GB by 07:0x | 0.1 MB | - |
| 48376 | `archive_transcribe --once` child | **27.9 GB** | **4.1 GB** | **6 119 995** |

6.12 M read ops over 27.9 GB = **4.4 KB per read**. Nothing in this tree reads
big blocks: it is thousands of small reads, which is exactly the shape that
makes the *worst volume* (I: holds the DB, the code and the Chrome profile)
stutter instead of streaming.

The DM's 33.6 / 62.8 MB/s are the *instantaneous* tree rate at the episode.
The pull grandchildren alone carry that: `ffmpeg -readrate 1x` writes one
audio stream per lane, measured 8.2 MB/s (python/48376) plus 9.1 and 14.5 MB/s
in the two ffmpeg pulls at the same minute — i.e. up to 43.5 MB/s of
*continuous* write with three look-ahead lanes, on top of the transcribe pass.

## 2. Attribution — one real pass, every byte billed to its call site

Instrument: the repo's own `runs/TC-20261109-data/pass-once.py` entry
(`_run_worker(once=True)` — the same path the CLI child runs) wrapped with a
per-call-site IO meter (process IO counters read across each wrapped call;
nested calls therefore double-count, so read the table as "what this call
included"), on a **clone** DB, against the real audio of an 18 343 s VOD
(`G:\Temp\vodrip-transcribe-twitch-PROBEVID\audio.flac`, 316 MB FLAC). The
pass ran to completion: VAD -> ASR -> 1 448 inserts -> events -> transcript-fix.

| site | calls | read MB | write MB | reads |
|---|---|---|---|---|
| `_transcribe_audio_source` | 1 | 3 172.9 | 657.9 | 235 018 |
| `_parakeet_model` (`archive_transcribe.py:2812`) | 3 | **1 256.5** | 0.0 | 440 |
| `_ShardedAudio.read` (`archive_transcribe.py:6332` ASR chunk reads) | 3 715 | **1 083.9** | 2.4 | 8 528 |
| `_transcribe_chunks_hybrid` | 1 | 847.4 | 70.3 | 13 834 |
| `_decode_to_shards` (ffmpeg stdout -> shards) | 63 | 590.2 | **587.0** | **210 592** |
| `_clips_to_audio` | 1 692 | 260.5 | 2.5 | 4 240 |
| `archive_db.query` | 4 424 | 43.5 | 0.0 | 9 823 |
| `insert_transcript` (`archive_db.py`) | 1 448 | **30.5** | 69.7 | 5 357 |
| `vad_speech_seconds` | 62 | 20.2 | 0.4 | 2 416 |
| `transcript_fix.fix_segment` | 2 887 | 2.6 | 0.0 | 31 |
| `_append_manifest_entry` | 1 692 | 1.5 | 0.1 | 31 |
| `gpu_thermal_guard` | 1 692 | 0.9 | 0.2 | 50 |
| **process lifetime** | | **3 194.2** | **658.1** | **237 223** |

Reading it honestly:

- **The transcript insert is NOT the storm**: 1 448 inserts cost 30.5 MB read
  / 69.7 MB written. (Same conclusion as the in-vitro live-index insert test:
  11.7 kB read per row on a live-scale index.)
- **The audio round-trip is**: `_decode_to_shards` writes 587 MB of shards
  (210 592 write ops) and `_ShardedAudio.read` reads **1 083.9 MB back** for
  the ASR chunks — 1.67 GB of disk traffic per pass to hand the same PCM to
  the decoder that just wrote it. This is `_SHARD_SECONDS`/
  `_ShardedAudio` (`archive_transcribe.py:6332`), and it is the single largest
  byte producer in a pass.
- **The model is re-read 3 times per pass**: `_parakeet_model` 3 calls =
  1 256.5 MB. Two of them are the documented cpu+cuda sessions (`Parakeet
  recognizer loaded in 2.1s (provider=cuda)` / `1.5s`) — the third is a
  *rebuild for the same device* and is 418 MB of pure model re-read
  (`_load_parakeet`, `archive_transcribe.py:2760`).
- Everything else (events, fix, manifest, governor, queries) is noise.

## 3. The defect found in the log, with its blast radius

`backend/logs/worker.log` 2026-11-10:

```
06:52:38 VAD: 24579.7s total, 10882.9s speech (44%), 13696.8s dead air skipped
06:52:56 Parakeet recognizer loaded in 5.4s (provider=cpu ...)
06:53:00 Parakeet recognizer loaded in 4.0s (provider=cuda ...)
06:54:37 WARNING parakeet failed for kick/fc120f47-... (OperationalError: database is locked) — retrying job once
```

The retry re-enters `_transcribe_audio_source`, i.e. **the whole decode + VAD +
ASR is paid twice for one lock collision** (587 MB of shards rewritten,
1.1 GB re-read) — and the collision is manufactured by the job itself:
`archive_transcribe.py:8260` (pre-fix) called `archive_db.optimize_fts()` after
every transcribe job with >= 50 segments, and that helper
(`archive_db.py:5638` pre-fix) issued

```sql
INSERT INTO transcripts_fts(transcripts_fts) VALUES('optimize');
INSERT INTO messages_fts(messages_fts) VALUES('optimize');
```

FTS5's `'optimize'` **rewrites every segment of the index it is issued on, so
its cost is the index size**. Measured on the live archive
(`H:/VOD.RIP-data/archive.db`, read-only probe of the blob/docsize tables):

| index | segment blobs | docsize rows | docsize bytes read |
|---|---|---|---|
| `transcripts_fts` | 170.7 MB | 5 923 979 | 63.7 MB |
| `messages_fts` | 374.7 MB | 26 103 370 | 287.5 MB |

**One post-job call reads ~905 MB and rewrites the same**, 83 % of it
(`messages_fts`, 26.1M chat docs) an index the transcript job never wrote. It
also holds the write lock for seconds — longer than the 10 s
`PRAGMA busy_timeout=10000` under load — which is what produced the
`database is locked` above and therefore the double pass.

## 4. Fix at the source (declared ceiling, no throttle)

`backend/services/archive_db.py`:

```python
_FTS_MERGE_PAGE_CEILING = 8192      # 4 KiB pages -> 32 MiB per call, hard

def optimize_fts(tables=("transcripts_fts", "messages_fts"), *, merge_pages=_FTS_MERGE_PAGE_CEILING):
    budget = max(1, int(merge_pages))
    for fts in tables:
        execute(f"INSERT INTO {fts}({fts}, rank) VALUES('merge', ?)", (budget,))
```

`backend/services/archive_transcribe.py:7756` — the post-job choke point, so
the bound is testable:

```python
def _merge_transcript_fts() -> None:
    archive_db.optimize_fts(tables=("transcripts_fts",))
```

`('merge', N)` is FTS5's incremental form: it merges at most N pages and leaves
the rest of the index alone. **Ceiling: 32 MiB read + 32 MiB written per
transcribed job, on one index instead of ~905 MB read + ~905 MB rewritten on
two.**

## 5. Before/after pair — same instrument, same data

`py -3 tmp/measure-optimize-pair.py`: two identically seeded scratch DBs
(1 000 000 transcript + 1 000 000 chat rows each, same insert order; both
indexes end at 12 segments / 30.1 MB of `messages_fts` blobs). ARM A runs the
pre-fix statement pair verbatim, ARM B the landed path; both measured with this
process's own IO counters (`GetProcessIoCounters` via psutil) around the call:

```
before: messages_fts segments=12 segment_bytes=30.1 MB
BEFORE optimize() [both indexes, unbounded]       129.3 MB read    130.0 MB written     31576 reads   3.50s    74.0 MB/s
before: messages_fts segments after arm = 1
after: messages_fts segments=12 segment_bytes=30.1 MB
AFTER _merge_transcript_fts() [bounded]             2.7 MB read      2.8 MB written       670 reads   0.07s    82.4 MB/s
after: messages_fts segments after arm = 12
fts integrity-check: ok on both arms
```

**48x less read, 46x less written, 50x fewer read ops per job**, and the chat
index is left with its 12 segments instead of being collapsed to 1 (proof the
call no longer touches it). Scaled to the live indexes (905 MB of
blob+docsize vs 60 MB here, ~15x), the before arm is the ~905 MB read + ~905 MB
rewritten measured directly on the live tables in §3; the after arm stays at
the 32 MiB page budget regardless of index growth.

CANNOT-MEASURE in this pass: the *tree's* MB/s after the fix on a live
transcribe job — the running child (41892) holds the pre-fix code in memory and
the tree must not be restarted (a respawn costs the 1.65 GB model re-read). The
fix is live for the **next** child the supervisor spawns; a burst-triggered
`py-spy record` (20 MB/s threshold, `tmp/io-burst-spy.py`) was left armed on the
live child to capture that job's stack if it lands before this lane closes.

## 6. Producers this lane did NOT own (still on the table)

1. **`_decode_to_shards` -> `_ShardedAudio.read` round-trip: 587 MB written +
   1 083.9 MB read per pass** (`archive_transcribe.py:6332`). One audio array
   for a 5 h VOD is ~587 MB; the shard spill is a memory bound, not a disk
   bound on a 47.7 GB box. Fixing it means either keeping the PCM in memory
   under a declared ceiling or streaming ffmpeg output straight into the ASR
   chunks (no shard files at all). Sibling of the fix landed here; not touched.
2. **The third `_parakeet_model` build per pass** (418 MB re-read,
   `archive_transcribe.py:2812`): `_shared_models` is keyed by device, so the
   extra build is a same-device rebuild — a cache-key/caller bug, not a policy.
3. **Three concurrent pull lanes** writing real-time audio (~43.5 MB/s
   continuous) — the steady part of the DM's number; `_PULL_LANES`
   (`archive_transcribe.py:1385`), owned by the previous section's lane.
4. **`insert_transcript` FTS cost is small** (30.5 MB / 1 448 inserts): the
   live-scale insert experiment agrees (11.7 kB/row). No fix needed there.

## 4b. The same defect on the chat side (fixed in the same pass)

`backend/routers/archive.py:196` merged the FTS index after every chat
backfill with the same no-argument `archive_db.optimize_fts()` — i.e. it also
rewrote `transcripts_fts` (170.7 MB of segments + 63.7 MB of docsize), an index
a chat backfill never writes. It now passes `tables=("messages_fts",)` (the
index it just wrote) and inherits the same 32 MiB page ceiling. Its
off-the-event-loop rationale (py-spy on 2026-10-13, the MainThread inside
`optimize_fts`) still holds and is unchanged.

`backend/tests/test_transcribe_fetch_once.py:178` patched
`archive_transcribe.optimize_fts` with `create=True` — a name that only ever
existed as a patch target, not in the module. It now patches the real choke
point, `archive_transcribe._merge_transcript_fts`.

### Trade-off declared

`runs/TC-20261110-search-audit.md` (sibling lane, §2.1) measured that a single
`optimize_fts()` "never keeps up" with chat ingest (10.8 rows/s -> thousands of
leaf segments in `messages_fts`). A 32 MiB page budget per call does LESS
defragmentation per call than the old whole-index rewrite — that is the point:
the old call bought a full rewrite with a multi-second write lock on a 26.1M-doc
index, and the lock collision cost a *whole second transcribe pass* (the
`database is locked` -> retry chain in §3), i.e. more io than the merge saved.
FTS5's `('merge', N)` is the mechanism for doing bounded merge work repeatedly;
`archive_db._FTS_MERGE_PAGE_CEILING` is the one knob if the search lane measures
that the chat index needs a bigger per-call budget.

## 7. 63 010 IOPS from the API — the probe, not a loop (2026-11-10, dm-d861d47dcd1f2ffea712)

**The DM's measurement, verbatim shape:** pid 52132 `python.exe run.py`, 9.70 MB/s read
+ 3.43 MB/s write = **13.1 MB/s at 63 010 operations per second**, open handles on
`archive.db-shm` and `.archive.db.embeddings.2838935.{ids,mat}.npy`; H: is Disk #5
Partition #0, the SAME device as C: and `H:\pagefile.sys`.

**What had to be settled first: was a loop running, or was the window a burst?**
The same pid measured minutes later, with nothing churning:

| window | ops/s | read+write | private commit | cpu |
|---|---|---|---|---|
| the DM's 4 s tick | 63 010 | 13.1 MB/s | — | — |
| after the reload (pid 65940) | **137** | 0.06 MB/s | 0.83 GB | 3.1 % |

So the steady state is cheap and the 63 k was an EPISODE. The episode coincides with the
warm-coverage audit this lane ran over 45 channels × newest 8 (349 rows, one
`GET /api/preview/warm/status` each) — the instrument found the endpoint, not a runaway
thread. That still names a production defect, because the CLIENT asks the same endpoint
before every click.

**The cost of one probe, measured against the live API (io_counters delta / calls):**

| platform | ops/call before | wall/call before | ops/call after | wall/call after |
|---|---|---|---|---|
| kick | 613.1 | 19.7 ms | **9.1** | 3.7 ms |
| twitch | 452.9 | 22.9 ms | **69.0** | 3.3 ms |
| youtube | 278.4 | 8.1 ms | **125.1** | 6.9 ms |

**Cause, named file:line.** `warm/status` is documented "a handful of `stat` calls and one
small JSON read", but `_best_vod_head` and `playlist_cached` each did
`Path.glob(f"{platform}_{vid}_*")` over the head directory — **1 429 entries** on this box
(`H:\VOD.RIP-data\kd_preview\vod_head`: 506 `.json` + 506 `.bin` + 416 `.m3u8`). Two globs
per probe = one full directory read twice. YouTube's `prog_head` had the same shape over
**547 entries** (`services/preview/prog_head.py:413`).

**Fix.** One shared `os.scandir` listing per directory, cached 2 s and invalidated by every
write in-process (`invalidate_head_index()` / `invalidate_prog_head_index()` at the
`os.replace(tmp, bin_path)` and `meta_path.write_text` sites). The write-side invalidation is
what protects the gate's before/after contract: a warm that lands is visible on the very next
probe, with no TTL wait — bound by an arm that writes a head after a `ready:false` probe and
asserts `ready:true` on the next one, plus an arm that 26 probes cost exactly 1 listing.

**Declared ceiling.** A warm/status probe costs ≤ 1 directory listing per 2 s window per
directory, plus one `stat` + one small JSON read per tier it already had.

**Not done in this pass, said plainly:** the DM's step 2 (move `H:\VOD.RIP-data` off the
system disk) is IMPOSSIBLE on this box today — measured free space: **C: 20.4 GB, G: 28.4 GB,
H: 5.8 GB**, and the data dir is **22.02 GB** (`archive.db` 12.2 GB + the 2.88 GB embeddings
matrix). G: would receive 22 GB into 28.4 GB free, leaving 6 GB for a DB whose WAL has
already been measured at 15.7 GB. It stays where it is until a volume with real headroom
exists, and H: being at 99 % is itself the next item: the WAL needs room it does not have.

## 8. The python.exe(57648) tree, measured from the exact pids (2026-11-10 17:0xZ, dm-1f3111cf / dm-dee87c58 and the seven siblings)

**The DM's claim:** a `python.exe(57648)` tree at up to **273.5 MB/s**, 21 episodes in 60 min,
"4 procs io 22.8 MB/s (disk, creation) **on the owner's screen**", demand = measure, name the
file:line, cage at launch, prove before/after.

**The tree, resolved from the root's own ancestry (`psutil` over the whole process table):**

| pid | image | ppid | started | role |
|---|---|---|---|---|
| 57648 | `python.exe` | 21904 | 11-10 03:48:28 | `backend\worker_server.py` — the supervisor |
| 48548 | `python.exe` | 57648 | 11-10 16:58:32 | `-m services.archive_transcribe --once --poll-interval 2` |
| 33484, 64764 | `ffmpeg.exe` | 48548 | — | the two audio pulls |
| 31756, 42384, 55168, 57516 | `conhost.exe` | the above | — | consoles of each console image |

**Steady state, 60 s window, every pid sampled before and after (the DM's own shape):**

| pid | read | write | rops/s | wops/s | cores |
|---|---|---|---|---|---|
| 57648 supervisor | 0.04 MB/s | 0.00 | 9 | 0 | 0.00 |
| 48548 transcribe | 1.62 MB/s | 0.00 | 3 | 1 | 0.58 |
| 33484 ffmpeg | 0.00 | 0.20 MB/s | 0 | 1 | 0.08 |
| 64764 ffmpeg | 0.00 | 0.09 MB/s | 0 | 0 | 0.02 |
| 4 × conhost.exe | 0.00 | 0.00 | 0 | 0 | 0.00 |
| **tree total** | **1.66 MB/s** | **0.29 MB/s** | — | — | **0.68** |

So the 273.5 MB/s was an EPISODE, and the tree's episodes are its child boots: `worker.log`
carries exactly **20** `spawn: ... services.archive_transcribe` lines in the whole file, **4
today** (11:38:32, 12:43:44, 15:52:25, 16:58:32) — a boot pays the 1.65 GB first-inference
page-in, which is the burst, and nothing in the supervisor respawns faster than that.

**"On the owner's screen" is REFUTED, with an instrument.** `EnumWindows` over the eight exact
pids, class + title + `IsWindowVisible`: **0 windows, 0 visible** on all eight. The four
`conhost.exe` are the consoles of console images started with `CREATE_NO_WINDOW`
(`worker_server.py:1503-1513`), i.e. allocated but never painted — which is exactly the shape
the 2026-11-08 owner rule keeps: a hidden console, not a popup.

**Cage at launch, file:line (already the state of the code, verified not assumed):**

| clause | where |
|---|---|
| BLAS/OpenMP arena pinned to **2 threads** for the child | `worker_server.py:206-247` (`_BLAS_THREADS = "2"`, five env vars via `_child_env`) |
| `CREATE_NO_WINDOW` **and** `CREATE_NEW_PROCESS_GROUP` on the child | `worker_server.py:1503-1513` |
| BELOW_NORMAL priority (the whole subtree, ffmpeg included) | `hidden_spawn.background_flags` at the `Popen`, `worker_server.py:1605-1616` |
| pull concurrency **2 lanes**, not 3 | `archive_transcribe.py:1385` (`_PULL_LANES = 2`, this lane's earlier fix) |
| no child boot unless rows are open | `worker_server.py:1577` (`_queue_has_open_rows`) |

**Verdict.** The tree is not an uncaged launcher and not a window: it is one supervisor + one
`--once` child + two ffmpeg pulls, at 1.66 MB/s steady, with a 1.65 GB page-in per boot four
times a day, and its launches already carry the declared 2-thread arena and a hidden console.
The remaining io is the pull writing audio and the ASR reading it — the work itself.

## 9. The BLAS pin, proven on a POST-COMMIT child (2026-11-10 17:2xZ, w12:pB's ask)

The ask: "pid + private commit at 2 min of life and again at the idle hold; the child alive now
(2464, started 15:52:25) predates a9c822d8 by 40 s and cannot witness it."

**The commit's own clock: `a9c822d8` = 2026-11-10 15:53:05 -0300** ("transcribe child: pin the
BLAS/OpenMP arenas at 2 threads"). The child serving now is **48548, started 16:58:32** — 65
minutes AFTER that commit, so it is a post-commit child and it witnesses the pin.

| witness | reading |
|---|---|
| 48548 `-m services.archive_transcribe --once` (post-commit, ~40 min of life) | private **1.46 GB**, rss 0.76 GB, 31 threads |
| 2464 (pre-commit, the pid the card named) | dead; cannot witness |

**The pin's effect, A/B on this box (same interpreter, back to back, `tmp/blas_pin_arm.py`,
CREATE_NO_WINDOW, peak private sampled every 200 ms):**

| arm | private commit | rss | threads |
|---|---|---|---|
| bare `import numpy`, no BLAS env | **0.66 GB** | 0.03 GB | **24** |
| same import with the five vars at `"2"` | **0.05 GB** | 0.03 GB | **6** |
| delta | **606 MB per child** | 0 | 18 |

**That the launcher actually hands those vars over (not just declares them):**
`worker_server._child_env()` called with the BLAS vars stripped from the parent answers
`OMP/OPENBLAS/MKL/NUMEXPR/VECLIB = "2"` and `VODRIP_ARCHIVE_DB = H:\VOD.RIP-data\archive.db`
(arm asserts both). So the 606 MB is not a saving on paper: every `--once` boot skips it, and
there are 4 boots a day (section 8), i.e. ~2.4 GB of pagefile-backed commit a day that the box
no longer reserves for nothing.

## 10. dm-d1a2209661e9f7ea8e39 answered: the 14 938 ops/s arithmetic, and the instrument that was missing (2026-11-10 17:5xZ)

**The DM.** `python.exe(57648)` tree (cwd `backend`, `worker_server.py`) is the top measured
pressure: **io 62.1 MB/s at 14 938 ops/s over 4 procs**, signals `interrupt` + `disk`. Demand: name
file:line, cap at source with a declared ceiling, prove before/after, receipt, reply.

**Measured today, in order.**

| # | measurement | instrument | result |
|---|---|---|---|
| 1 | Is the tree the producer NOW? | `watcher profile 57648` (8.36 s window) | **0.0 % CPU, 0.2 % of a core, no io** — the pulse is over; the tree is a supervisor + `conhost` at rest |
| 2 | Do the io counters include SOCKETS? (would make the pulse network, not disk) | control script, `psutil.Process().io_counters()` around an 8 MB loopback `socketpair` transfer | counter moved **0.00 MB, 0 ops** → **sockets are NOT counted**; the pulse was FILE/device io |
| 3 | What is 62.1 MB/s ÷ 14 938 ops? | arithmetic on the DM's own numbers | **4 157 B/op** — page granular (4 KiB), i.e. SQLite pages / FTS frames, not byte-stream copies |
| 4 | Which path in this tree moves 4 KiB pages in bulk? | `archive_db.optimize_fts` + its measured cost (commit `0ec153a7`) | the post-job FTS merge: **129.3 MB read + 130.0 MB written in 3.50 s = 74.1 MB/s**, ≈**18 500 ops/s** at 4 KiB — the same order as 14 938 ops/s at 62.1 MB/s |

**So the class is named**: page-granular SQLite work inside the archive write path, and its worst
single burst measured on this box is the FTS merge, now bounded to **8 192 pages = 32 MiB per call**
(`archive_db.py:5717-5740`, `_FTS_MERGE_PAGE_CEILING` at `archive_db.py:5727`; caller `archive_transcribe.py:7851` passes
`("transcripts_fts",)` only, and `messages_fts` — 374.7 MB of blobs + 287.5 MB of docsize — is no
longer touched by a transcript job at all).

**What could NOT be measured, and why that was a defect, not an answer**: the child that produced
the 17:49Z pulse is gone, and **this tree logged no io number of its own** — the supervisor logged
spawns, watchdogs and rcs, never what the child moved. Every DM about this tree therefore had to be
answered by leaving the repo and profiling it from outside.

**The fix landed now: the instrument.** `backend/worker_server.py` `ChildIoMeter`
(`worker_server.py:310-357`) samples the child **and its grandchildren (ffmpeg)** every 2 s while
they are ALIVE — a counter read after exit is a dead pid, which the first version proved by
reporting `io 0.0 MB` for a child that had read 96 MB — and `_child_cost` logs one line per spawn:

```
child cost: child io 96.7 MB + self io 0.0 MB over 5.8s = 16.82 MB/s (> ceiling 4.0 MB/s), rc=0
child cost: child io 0.7 MB + self io 0.0 MB over 5.3s = 0.13 MB/s (<= ceiling 4.0 MB/s), rc=0
```

Both arms above are real runs of the landed code (`backend/tests/test_child_io_meter.py`, busy arm
reads 24 MB and MUST be attributed; idle arm MUST stay quiet). **Declared ceiling:
`IO_CEILING_MBPS = 4.0` per tree**, the same 4 MB/s `background_server.WRITE_CEILING_MBPS = 4.0`
already holds its own four services to, and every spawn line now says `>` or `<=` it.

**What this buys the next DM**: the answer stops being "measure it from the watcher" and becomes a
`worker.log` line naming the child's bytes and the ceiling it broke, on the minute it happens.
No behaviour of the transcription itself changed — the cost cuts that exist (2 pull lanes, 32 MiB
merge, 2-thread BLAS pin, RSS cap, BELOW_NORMAL, hidden console) are sections 8-9 above.

## 11. The stutter was THIS lane's own probe: one app boot per row (2026-11-10, dm-3c32a2ef17e369ae9870)

The watcher's culprit for dm-3c32a2ef was `python.exe(11204)`, and its argv — pasted in the DM — is
`-c "import json,sys,traceback … from services.preview import session as S; info =
S.resolve_stream_info(sys.argv[2]) …"`: the inline probe of `scripts/measure-warm-coverage.py`. The
lane accused itself, correctly.

**1. The path, named.** `scripts/measure-warm-coverage.py`, pre-fix `classify_miss(url):` (HEAD line
128) which ran `subprocess.run([...])` at HEAD line 166 — **one child per URL**. Each child paid the
whole backend boot (`services.preview.session` → torch/parakeet-family imports and their file opens)
to answer for ONE row, so a 35-row fleet classification paid 35 app boots. That is the arithmetic of
the DM's own number: 118 893 io ops at 0.9 MB/s = **7.6 bytes per op** — page-granular opens, not
payload. The work was never the tape; it was the boot.

**2. The fix, at the source, with a declared ceiling.**

| constant / line | value | why |
|---|---|---|
| `scripts/measure-warm-coverage.py:128` `_MISS_PROBE_BATCH` | `24` urls per child | the app import is paid ONCE per batch |
| `:129` `_MISS_PROBE_TIMEOUT_S` | `600` s **per batch**, not per row | a bound that does not serialise |
| `:130` `_MISS_PROBE_CHILD_THREADS` | `"2"` (`OMP_NUM_THREADS` + `MKL_NUM_THREADS`) | the child's BLAS pools are pinned |
| `:209-211` | env carries the pin into the child | |
| `:216-219` | `CREATE_NO_WINDOW` on the child | the class rule: a console child of an agent is never spawned bare |
| `:212-249` | `for start in range(0, len(ordered), 24)` | the fan-out is the batch, not the row |

Rows whose class is already on disk never reach the resolver at all (`render()` filters
`head_mode` before it builds the URL list, `:298-310`) — a pre-existing property, re-stated here
because the DM asked for cache/resume and it already existed.

The whole run is launched behind the cage: `python -m watcher run --cpu 20 -- <script>`, and the
children inherit the Job Object. Caging at launch is the rule; this lane had been running the probe
bare, which is how a 42-second job earned a stutter DM.

**3. Before/after, same instrument, same rows** (`py -3 scripts/measure-warm-coverage.py` path,
`classify_misses`, on VfJedNCmmIU / ZYuSNsj7gPw / H6M9nmHBIS4):

| | children | wall | per-row cost |
|---|---|---|---|
| before (one child per row) | 3 | **109.4 s** (22.4 / 30.5 / 56.5) | 36.5 s |
| after (one child per batch of 24) | 1 | **42.2 s** | 14.1 s |

The remaining 42.2 s is ONE app boot plus three resolves. The split between those two is NOT
separately measured in this pair — what the pair establishes is the end-to-end cost of the SAME three
rows with 3 boots (109.4 s) versus 1 boot (42.2 s), i.e. the cost that is left is the measurement, not
the fan-out passing it through one process start per row.

**4. Two corrections this measurement forced, landed in the same pass.**

- The muxed test now calls the PRODUCTION predicate (`services.preview.session.
  _deduped_progressive_variants`), not a local "both codecs" test — the local test called HLS muxed
  formats "progressive" and mislabelled `VfJedNCmmIU` as unwarmable. `_why_from_verdict` therefore
  answers in the leg's own vocabulary (`no muxed tier` / `real miss: a progressive muxed tier exists
  and the head is cold`), `:154-180`.
- **Receipt §18.2 was wrong and is corrected here.** It claimed `VfJedNCmmIU` answers `video only` at
  every height. A full `yt-dlp -F` (2026-11-10) says otherwise: **47 format rows, 1 muxed —
  `18 mp4 640x360 30 2│1.47GiB 530k https avc1.42001E mp4a.40.2 44k [pt] 360p`**. On disk,
  `H:\VOD.RIP-data\kd_preview\prog_head\VfJedNCmmIU_360.bin` is 10 123 077 B with
  `head_seconds: 6.0` — a head WAS captured at 360 — and a LATER resolve then wrote
  `VfJedNCmmIU_360.noprog.json` (`{"reason": "no_muxed_progressive"}`) **over the same height**,
  contradicting both. 13 `.noprog.json` notes exist; at least this one is refuted by its own head.
  The instrument now says `RECORDED, not proven` and names the refutation (`:271-297`, `:312-323`);
  the class is not silently counted as unwarmable. `--self-check` exit 0 after the change.

**5. What this lane did NOT do**: it did not kill pid 11204 (it was a probe child that had already
exited, and the fix is at the launcher, not at the victim), and it did not raise any pass bound.
Owner rule applied literally: optimize the work, never stop it.

**6. The retro's one change: the fan-out CAGES ITSELF at launch.** Batching is a cost cut; memory is
what failed. The guard is the repo's ONE self-cage, not a new one: `main()` calls
`scripts/lib/cage.py::ensure_caged(cpu=20)` before any resolver work (`:494-497`), which re-execs the
script under `watcher run --cpu 20` and puts every batch child in the same Job Object. It is
idempotent through `VODRIP_CAGED=1`, it WARNs and runs where the watcher is absent
(`scripts/lib/cage.py:15-17`, "never fails closed"), and the two modes that spawn nothing
(`--self-check`, `--plan`) are exempt. Arms measured on this box:

| arm | command | verdict |
|---|---|---|
| bare, resolving mode | `py -3 scripts/measure-warm-coverage.py --channel __no_such_channel__` | **rc 0** after `cage: re-exec under \`watcher run --cpu 20\` (pid 35196)`, audit ran (`misses=0`) |
| bare, `--plan` | `py -3 scripts/measure-warm-coverage.py --plan` | **rc 0**, no cage line, `plan=103 live_newest8=103 overlap=94 never_planned=9` |
| `--self-check` (either) | `… --self-check` | **rc 0**, `self-check OK` |

An earlier draft of this section had a hand-rolled ancestry probe that REFUSED (rc 2) instead; a
review of it found three false refusals — `watcher run` without `--cpu` (which still caps at the
steady ceiling, `I:/!watcher/watcher/launcher.py:194`), a box without `psutil`, and `--plan` — so it
was replaced by `ensure_caged`, which is the shape the rest of this repo already uses
(`scripts/archive-author-index.py:84-86`).

**7. The live pair the DM asked for (item 4), measured while the batched run was alive.**
`python -m watcher perf`, sampled 50 s into the 35-row fleet classification:

```
SAMPLE   cpu=68.0%  commit=74.3%  ram_free=19.1G  dpc=0.71%  irq=1.47%  disk_lat=0.0ms  stall_gap=19ms
DISK     worst=H  q_now=0  q_avg=0.35  busy=34.9%  r=0.11MB/s  w=55.34MB/s  lat=0.04ms  ops=14157
         G: busy=1.6% lat=0.34ms   I: busy=0.8% lat=0.34ms   C: busy=0.2% lat=0.06ms
PROCESSES  54352 python.exe  cpu=27.0%  commit=0.21G  io=9.39MB/s   (NOT attributed: no argv read)
```

The volume the stutter DM was about (H, `archive.db` + the head cache) reads **q_now=0, latency
0.04 ms** with the batch running. What is left in the sample is other lanes' traffic
(`python.exe(19060)` at 29.68 MB/s on C, msedge at 8.26/7.86) — `54352` is NOT credited to this tree,
because that sample read no argv for it.

**What the census CANNOT show, stated so it is not overread**: one child was alive at any instant
BEFORE the fix too — `render()` classified in a plain `for row in misses:` loop
(`git show HEAD:scripts/measure-warm-coverage.py:242,260` → `classify_miss(row["url"])`). The number
that changed is children PER RUN, not children at once. Measured on the 35-row fleet this time: the
instrumented run printed `CHILD#1 start` then `CHILD#2 start` — **2 children for 35 rows**
(`tmp/measure_batch_children.py`, throwaway, spies on `subprocess.run` and asserts the count) —
against **35** on the pre-fix code. The one process the census DID identify as this job is
`64452 python.exe -c "import json,sys … for url in sys.argv[2 …"`, read by argv.

## 12. The pull decoded the audio it had just written — 476.9 MB read per finished part (2026-11-10, dm-10ccd2aac7789b73a8cd)

**The DM's number, re-measured before believing it.** `dm-10ccd2aac7789b73a8cd` ranked the tree of
`python.exe(57648)` (`backend/worker_server.py`) first: *io 27.4 MB/s at 473.2 ops/s over 5 procs,
signals scheduler+disk*. Both instruments the DM demands, run on that pid at once:

```
python -m watcher perf            (7.99 s, whole box)
  1794350430  11253ms  tick.stall  dpc=0.79%  disk=0ms  -> System
  1794350498    316ms  tick.stall  dpc=0.61%  disk=0ms  -> ffmpeg.exe (pid 66748)
  1794350533   1769ms  tick.stall  dpc=1.00%  disk=0ms  -> ffmpeg.exe (pid 54056)
  1794350545   4581ms  tick.stall  dpc=0.95%  disk=0ms  -> ffmpeg.exe (pid 54056)
python -m watcher profile 57648   (8.48 s window)
  cpu=0.2% of one core   threads_seen=10   attributed=0.02s   (tid=49140 only)
```

**Verdict: the API is a WAITER, not the producer.** `cpu=0.2%` of one core and 0 io bytes in the
window void the *process* attribution and re-point it at the tree: the same-window `perf` rows name
`ffmpeg.exe` children, and the per-process io census over that tree (5 s, psutil `io_counters`)
found exactly three producers, all of them the transcribe pull:

```
 57648 python.exe    0.00 rd  0.00 wr MB/s   (the API)
 67320 python.exe    0.00 rd  0.00 wr MB/s   services.archive_transcribe --once --poll-interval 2
 64616 ffmpeg.exe    0.00 rd  0.26 wr MB/s   262 144 B/op   life: 205.0 MB written / 18.6 min
 50308 ffmpeg.exe    0.00 rd  0.10 wr MB/s   262 144 B/op   life: 110.6 MB written / 18.6 min
 63704 ffmpeg.exe    0.00 rd  0.16 wr MB/s   262 144 B/op   life:   6.0 MB written /  1.0 min
TOTAL tree 0.52 MB/s, 262 144 B/op
```

Three ffmpeg = the DECLARED ceiling (`_PULL_LANES = 2` + the running job's own pull,
`archive_transcribe.py:1393,1407`), each `-readrate 12 -threads 1`, below-normal. The 27.4 MB/s in
the DM was the spike at the episode, not the regime: the tree reads 0.52 MB/s now, and `perf`'s own
`disk=0ms` says the volume it named was not in service.

**The real defect the instrument exposed, and it is a full-file read nobody needed.** Immediately
after a CLEAN pull, `_fetch_into_parts` measured the part by DECODING it —
`_flac_seconds_probe(part)` at `archive_transcribe.py:6283` — because the probe was designed for the
other case (a killed part, whose header cannot be trusted). Measured on the biggest real part on
this box (`G:\Temp\...kick-87f48a31.../part-0006.flac`, **476.9 MB**), both commands, same file,
`watcher run --cpu 20`:

| instrument | wall | bytes read | ops | B/op |
|---|---|---|---|---|
| `ffmpeg -i part -f null - -progress pipe:1` (pre-fix path) | **11.45 s** | **475.9 MB** | **14 527** | 32 761 |
| `ffprobe -show_entries format=duration` (post-fix path) | **0.06 s** | **0 MB** | **0** | – |

So the pull paid a 41.6 MB/s read burst — the same class this receipt's section 7 and
dm-55255b12d28d264f5849 recorded — for a number the file's own `STREAMINFO` already carries, on
every attempt that finished cleanly.

**FIXED at the source (`archive_transcribe.py:5633`, `_clean_part_seconds`), not by capping
anything.** The part ffmpeg exited 0 on is measured from its header; the decode stays the authority
everywhere else. Two guards, because a header is only trustworthy in one state:

* **placement** — the caller reaches it only after `returncode != 0 -> raise`, and a clean close is
  the only state in which the FLAC muxer rewrites `total_samples` (it writes 0 at open, seeks back on
  close);
* **`max_seconds`** — the row's own duration. A header longer than the VOD cannot describe this part,
  so it falls to the decode.

The value lands in the probe's own `(size, mtime_ns)` sidecar, so every later probe of that part is a
hit too. **Fails closed both ways**: a header over-report is refused by `max_seconds`, and if one ever
slipped through, `_finalize_fetch_parts` refuses the join (`"a part went missing — keeping what is
left for the next attempt"`) instead of dropping audio.

**Proof on a REAL killed pull** (the shape that must keep decoding). ffmpeg writing a sine to
`part-0001.flac`, `kill()` at 1 835 008 B: `_probe_duration_sec` = **None** (STREAMINFO stayed 0),
`_clean_part_seconds` fell through to the decode and answered **313.49 s, True**. That is why the
header is safe here and useless there.

**ARMS** (`backend/tests/test_transcribe_fetch_resume.py`, 3 new, 14 passed in the file):
* `test_a_cleanly_closed_part_answers_from_its_header_without_decoding` — monkeypatches
  `_flac_seconds_probe` to raise; the header path must answer anyway.
* `test_a_killed_part_has_no_header_and_still_decodes` — builds the killed fixture for real (SIGKILL
  mid-write) and proves the decode is reached.
* `test_a_header_longer_than_the_row_cannot_describe_the_part` — the `max_seconds` bound.
* **RED on pre-fix code**: `git checkout -- backend/services/archive_transcribe.py` → 3 failed
  (`AttributeError: module 'services.archive_transcribe' has no attribute '_clean_part_seconds'` — the
  probe was unconditional, so there was no clean-close branch to name), 1 passed; restored, 14 passed.

**Ceiling, declared as a number:** the pull keeps `_PULL_LANES = 2` (+1 for its own running job),
`-readrate 12`, `-threads 1`, below-normal priority; the probe it no longer pays was 476 MB and
11.45 s of device read per finished part. Nothing was throttled: the same audio is pulled, the same
transcript is produced, one full-file decode per part is gone.

## 12b. `VodripAgentKill` painted a console on every fire — the machine did not match its own installer (2026-11-11, dm-8b883b954afe13be1264)

w12:p7's `console-spawn-audit.py --tasks-all` named the action:
`powershell.exe -NoProfile -NonInteractive -ExecutionPolicy Bypass -WindowStyle Hidden -File ...AGENT-~1.PS1`.
`powershell.exe` is PE subsystem 3, so Task Scheduler (console-less) allocates a console and Windows
Terminal paints it, whatever `-WindowStyle Hidden` says.

**The repo already had the fix and the machine did not.** `scripts/install-agent-elevation.ps1:59`
registers `wscript.exe //B //Nologo scripts/agent-elevated-kill-broker-hidden.vbs` (wscript = PE
subsystem 2, and the .vbs starts the broker with `WScript.Shell.Run ..., 0`). The live task was
registered 2026-10-26, eleven days before that launcher existed, and never re-installed.

Fixed by re-running the installer under `CREATE_NO_WINDOW`, then verified by reading the task back:

```
schtasks /query /tn VodripAgentKill /xml ONE
  <Command>wscript.exe</Command>
  <Arguments>//B //Nologo C:\Users\ADMINI~1\Desktop\NOVAPA~3\TESTE\VOD.RIP\scripts\AGENT-~1.VBS</Arguments>
schtasks /Run  -> "Último resultado: 0"
console-spawn-audit.py --tasks-all -> "0 in-scope scheduled task action(s) name a CONSOLE program and will paint"
```

## 13. A DELETING sweep keyed on a bare pid, and the probe that decoded what it had just written (2026-11-11, dm-28f2254a6ed3aa2 + the pull-probe class)

### 13.1 The owned scratch dir: a number is not an identity

Three persisted classes carry their birth and each reader enforces it (measured, read, not inferred):
`*.noprog.json` = `{"ts", "reason"}` with `age >= _NO_PROGRESSIVE_TTL_SEC (6 h) -> unlink + False` at
read time (`prog_head.py:341,376,390`); `_budget_refused` = `vid -> time.monotonic()` re-checked on
every read (`prog_head.py:1173-1189`); the head meta = `ts` + `total` + `lmt` + `dash_mux`, with the
byte file's mtime gated by `_PROG_HEAD_TTL_SEC` on load and the identity checked against the live
upstream (`_prog_head_stale_reason`, `prog_head.py:918`).

The gap was elsewhere: `.owner` on a job scratch dir was `str(os.getpid())`, and TWO sweeps DELETE on
it — `worker_server._sweep_child_scratch` (post-kill) and
`archive_transcribe._reap_stale_transcribe_dirs` (orphans). Windows reuses pids and this box rebooted
on 2026-11-11, so after a restart a stale marker's number can name a live process that never touched
the dir. FIXED: `.owner` is `pid:create_time` (`_scratch_owner_text`) compared through
`scratch_owner_is` — number AND birth within `_SCRATCH_OWNER_BORN_TOLERANCE_S = 0.05` (float
formatting, not a heuristic window). The kill path captures the child's birth while it is ALIVE
(`worker_server._proc_birth` at spawn, carried into the sweep) because a post-mortem read of a dead
pid cannot answer; a bare-pid marker (older builds, no psutil) keeps the pre-fix rule, so no existing
dir becomes unreclaimable.

**The leak that measurement found, on this box**: census of `G:/Temp/vodrip-*` = **103 dirs,
10.75 GB, ZERO markers naming a live pid**, of which **97 dirs were past the 6 h no-marker floor**.
The project's own reaper run under the app's own TMP root (`TEMP=G:/Temp`), `watcher run --cpu 15`:

```
tempdir = G:\Temp
scratch before 10.75 GB  after 7.69 GB  freed 3.06 GB in 3.5s
```

Two facts that run also proved, and that a probe must not get wrong:
* with the shell's default `TMP` (`C:\...\Temp`) the same call frees **0.00 GB in 5.9 s** — the sweep is
  bound to the child's TMP, so any measurement of it must set `TEMP/TMP` to the app's root or it
  measures an empty directory and reports success;
* the remaining 7.69 GB is `vodrip-shards-*` aged 0-23 h and `_reap_stale_shard_dirs`'s declared floor
  is **24 h** (`archive_transcribe.py:8669`) — correct behaviour, a waiting period, not a leak.

### 13.2 The pull decoded the audio it had just written

`_fetch_into_parts` measured its finished part by DECODING it (`_flac_seconds_probe`), 476.9 MB and
11.45 s of device read per part on this box. A part ffmpeg exited 0 on has been closed, and the FLAC
muxer rewrites `STREAMINFO total_samples` on close, so the header is the decoded length there:
`_clean_part_seconds` (archive_transcribe.py:5700) reads the header and falls back to the decode
everywhere else. Measured on the same real part: header 0.06 s / 0 MB / 0 ops vs decode 11.45 s /
475.9 MB / 14 527 ops. Killed pull, measured: ffmpeg killed at 1 835 008 B -> header `None` ->
decode answered 313.49 s, so the header is safe there and useless there, exactly as designed.

The review found three things in that change, all fixed in the same pass:
1. the docstring advertised `max_seconds` as the guard against a truncated-after-close header — it is
   not (such a header equals what ffmpeg wrote, which is <= the row by construction); the guard is the
   CALLER's clean-exit precondition, and the docstring now says so;
2. a real defect: `_probe_duration_sec` can raise `TimeoutExpired` / `RuntimeError`, which escaped
   `_clean_part_seconds` and failed the attempt where the pre-patch path decoded the same part fine —
   now every probe failure falls through to the decode (`except Exception`, DEBUG log), with an arm
   that raises `TimeoutExpired` and asserts the decode is reached;
3. `_flac_seconds_probe`'s own docstring still claimed "cost is negligible — 0.14 s for 600 s"; replaced
   with the measured 11.45 s / 475.9 MB at 41.6 MB/s.

The `.owner` change was reviewed too: the reviewer caught `except OSError` no longer covering the
`UnicodeDecodeError` its own `read_text` raises (one corrupt marker on a FAT temp volume would have
ended the whole sweep at that entry) — restored to `except (OSError, ValueError)` — and the missing
arm for the kill-path wiring, now covered by `test_the_kill_path_sweep_compares_identity_not_the_number`
(same pid + wrong birth survives, matching birth is reclaimed, a corrupt marker does not abort the
sweep).

### 13.3 Arms

```
backend/tests/test_transcribe_scratch_reclaim.py      6 -> 9 passed
backend/tests/test_worker_sup_no_boot_storm.py + test_scratch_db_teardown.py   32 passed
backend/tests/test_transcribe_fetch_resume.py         14 -> 15 passed
```
Red-watched before the fix: `test_a_recycled_pid_no_longer_keeps_an_orphan_forever` ->
"a pid recycled by a live process kept a dead job's audio forever"; the three probe arms -> 3 failed
(`AttributeError: module 'services.archive_transcribe' has no attribute '_clean_part_seconds'`).
