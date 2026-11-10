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
