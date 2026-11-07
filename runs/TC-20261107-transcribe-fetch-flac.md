# TC-20261107 - the whole-VOD audio fetch: PCM wav -> FLAC s16

Lane receipt, kept out of `tmp/` (ignored by git) and into the record of record.
Measured 2026-11-07; landed in 9815fc4f; summarised in `runs/TC-20261027-preview-3s.md` §178.

---

# receipt — WorkerServerCeiling2 (worker tree disk pressure)

status: done
card: worker_server.py CPU/disk pressure -> cap at source, prove before/after

## Attribution (measured, before)

tree: 48468 `worker_server.py` -> 2980 `-m services.archive_transcribe --once
--poll-interval 2` -> 4748 ffmpeg (whole-VOD HLS -> PCM wav)

- ffmpeg cmd observed live (Get-CimInstance):
  `-threads 1 ... -i <audio_only/index-dvr.m3u8> -threads 1 -vn -ac 1 -ar 16000
   -f wav G:\Temp\vodrip-transcribe-twitch-2914020757-lh6i4ud8\audio.wav`
- artifact 3,483,893,760 B (= 30.24 h of PCM) at 13:42; VOD row duration_sec
  = 141,462 s (39.3 h) -> the 30 min bound (archive_transcribe.py:4143) cut it
  at 77%; worker.log 13:12:31 (resolve #1) -> 13:42:39 (resolve #2, +30m08s)
- same argument shape in isolation: 192,675,840 B / 23.7 s = **8.13 MB/s
  write** (the DM's "io 8.1 MB/s"), 927 IOPS, ffmpeg **76.5% of one core /
  12 threads**; machine sample 2 carried `stutter.machine ... measured=2 ...
  interrupt_measured=12.727` (line 10%), disk_lat 1.8-10.0 ms
- supervisor 48468 itself: `watcher profile` = 0.2% of one core, 10 threads,
  0 IO -- it is not the consumer; its child is
- 60 s spawn treadmill (background_server tick; log 11:15:49..11:30:49, one
  losing boot per minute) costs **0.10 s** CPU per boot (measured import of
  worker_server) = 0.17% of a core -> declared NOT the pressure, no change

## Change

1. backend/services/archive_transcribe.py:4368-4370 -- fetch writes
   `-sample_fmt s16 -c:a flac -f flac` instead of `-f wav`
   (`_FETCH_CODEC_ARGS`); artifacts renamed audio.wav -> audio.flac (1315, 4510)
2. `_FETCH_BYTES_PER_MEDIA_SEC = 19_600` declared at 4142 with the measured table
3. backend/conftest.py:342 -- `vodrip-transcribe-` added to
   `_WORKER_OWNED_PREFIXES`: the test reaper was deleting the worker's
   in-flight audio (the 3.48 GB dir vanished 13:46->13:47 while a pytest
   session ran in the same %TEMP%)
4. backend/tests/test_preview_asr_subtitles.py:146-154 -- the fetch test now
   asserts the container (`-c:a flac`, `-sample_fmt s16`), not just "no -t"

## Before / after (fixed 600 s of media, same VOD, same argv)

| metric        | wav        | flac s16  | delta   |
|---------------|------------|-----------|---------|
| bytes         | 19,200,078 | 9,943,059 | -48.2%  |
| write ops     | 672        | 672       | 0       |
| all IO ops    | 4,392      | 3,791     | -13.7%  |
| ffmpeg CPU    | 1.48 s     | 1.05 s    | -29%    |

Machine, real code path, 39.3 h VOD: after = cpu 56.7%/58.9%,
disk_lat 0.2/0.1 ms, ffmpeg profile 28.2% of one core, no `stutter.machine`
verdict. Before (reproduced) = cpu 70.0/83.6%, disk_lat 10.0/1.8 ms,
interrupt 12.727%. Caveat: other processes' load varied run to run; the
deterministic delta is the fixed-media table.

## Completion (real path, real network)

`audio.flac` 11,534,336 B -> ffprobe `flac 16000 1` -> `_decode_to_shards`
2 shards / 9,411,840 samples = 588.24 s -> VAD 108 regions / 276.90 s speech
-> `_plan_chunks` 88 chunks -> `parakeet_segments_from_array` 10 segments /
821 words / 122 s wall, non-empty text with word timestamps.
Tests: `pytest -k "transcribe or preview_asr or download_pool or scratch"`
= **192 passed, 1 skipped**.

## Declared ceilings on this box

- transcribe jobs in flight: `queue_policy.transcribe_job_concurrency() == 1`
- CPU threads: `_cpu_thread_budget() == 8` (40% of 20); `_worker_plan ==
  [cuda/int8, cpu/int8, cpu/int8]`
- network slots: `_NET_MIN/_NET_MAX/_POOL_SIZE = 2/8/8`; the audio fetch holds
  exactly 1 (`_governor_download_acquire`)
- ffmpeg: `-threads 1` (does not cap ffmpeg's own 12 threads; measured cost
  0.28-0.77 core)
- fetch wall bound: `_REMOTE_AUDIO_FETCH_TIMEOUT_S = 1800`
- fetch bytes: `19,600 B per media-second` -> 39.3 h VOD = 2.31 GB (was 4.53 GB)

## CACHE/PRICE

- task/agent: WorkerServerCeiling2
- source: G:\env-data\superharness\usage_telemetry\model-usage.jsonl
- cache: read=UNKNOWN — cache-read field absent or invalid on one or more matched usage rows write=UNKNOWN — cache-write field absent or invalid on one or more matched usage rows hit=UNKNOWN — input/cache-read denominator incomplete or zero; universe: 0 usage rows from G:\env-data\superharness\usage_telemetry\model-usage.jsonl; instrument: scripts/cache-task-report.sh
- price: UNKNOWN — cost field absent or invalid on one or more matched usage rows; no complete total or rate card available; UNKNOWN — no usage rows matched, so there is no price to partition
- when-failed: UNKNOWN — no ledger break row attributable to this task: 1831 provider-request (kind=call) prefix-break rows exist, 0 attributable to keys ['WorkerServerCeiling2']; this task's identity matches no ledger row; agent_id is present on 26538 of 105775 ledger rows and on every row written since 2026-09-21T20:45:15.452000+00:00 (state=KEY-ABSENT; population: 0 of 105775 ledger rows carry this identity; window: UNKNOWN — ts_unix_ms absent on the rows in scope; key: agent_id/session_id in the SH ledger)
- where-failed: UNKNOWN — no ledger break row attributable to this task: 1831 provider-request (kind=call) prefix-break rows exist, 0 attributable to keys ['WorkerServerCeiling2']; this task's identity matches no ledger row; agent_id is present on 26538 of 105775 ledger rows and on every row written since 2026-09-21T20:45:15.452000+00:00 (state=KEY-ABSENT; population: 0 of 105775 ledger rows carry this identity; window: UNKNOWN — ts_unix_ms absent on the rows in scope; key: agent_id/session_id in the SH ledger)
- report generated_at: 2026-11-07T17:45:52.694131+00:00
- usage rows: 0
- model + route: UNKNOWN — no provider usage rows matched
- input tokens: UNKNOWN — input field absent or invalid on one or more matched usage rows
- output tokens: UNKNOWN — output field absent or invalid on one or more matched usage rows
- cache-read tokens: UNKNOWN — cache-read field absent or invalid on one or more matched usage rows
- cache-write tokens: UNKNOWN — cache-write field absent or invalid on one or more matched usage rows
- hit ratio: UNKNOWN — input/cache-read denominator incomplete or zero
- cost: UNKNOWN — cost field absent or invalid on one or more matched usage rows; no complete total or rate card available
- price partition: UNKNOWN — no usage rows matched, so there is no price to partition
- prefix breaks: UNKNOWN — no ledger break row attributable to this task: 1831 provider-request (kind=call) prefix-break rows exist, 0 attributable to keys ['WorkerServerCeiling2']; this task's identity matches no ledger row; agent_id is present on 26538 of 105775 ledger rows and on every row written since 2026-09-21T20:45:15.452000+00:00 (state=KEY-ABSENT; population: 0 of 105775 ledger rows carry this identity; window: UNKNOWN — ts_unix_ms absent on the rows in scope; key: agent_id/session_id in the SH ledger)
- WHEN / WHERE failed:
UNKNOWN — no ledger break row attributable to this task: 1831 provider-request (kind=call) prefix-break rows exist, 0 attributable to keys ['WorkerServerCeiling2']; this task's identity matches no ledger row; agent_id is present on 26538 of 105775 ledger rows and on every row written since 2026-09-21T20:45:15.452000+00:00 (state=KEY-ABSENT; population: 0 of 105775 ledger rows carry this identity; window: UNKNOWN — ts_unix_ms absent on the rows in scope; key: agent_id/session_id in the SH ledger)
- verdict: UNKNOWN — no task-level acceptance verdict is stored; ratio is descriptive, not a prefix-stability decision

## GATE-CHANGE REQUEST

gate: `backend/tests/test_preview_asr_subtitles.py`
::test_whole_vod_fetch_still_works_through_the_shared_resolver` (the only
executable check on the archive fetch's argv).

hole: it asserted the *absence* of `-t` and nothing about the container, so a
fetch that wrote PCM wav (32,000 B per media-second, the 8.13 MB/s write that
stalled the box) stayed green. The cost ceiling was prose in a comment.

patch (landed, lines 146-154):

```python
    cmd = seen["cmd"]
    assert "-t" not in cmd, "the archive path must stay unbounded"
    assert cmd[cmd.index("-c:a") + 1] == "flac", cmd
    assert cmd[cmd.index("-sample_fmt") + 1] == "s16", cmd
```

non-vacuity control (executed): with `_FETCH_CODEC_ARGS = ["-f", "wav"]`
injected by a pytest plugin, the test goes **RED** —
`FAILED ... ValueError: '-c:a' is not in list` — and with the real constant it
is **GREEN** (`1 passed`). A second control for the `-sample_fmt` leg is the
same test with `_FETCH_CODEC_ARGS = ["-c:a", "flac", "-f", "flac"]` (ffmpeg
then picks s24: measured 32,335 B/s, zero saving).

## SELF-AUDIT

- protocolos em falta: the DM asked for `watcher profile <pid>` on the *live*
  worker while a job runs. I could not produce that for the patched code: the
  API process keeps the old module in memory and I may not restart the app, so
  I profiled the same code path invoked directly (real HLS, real ffmpeg).
  Differently: ask for a sanctioned restart window before the measurement, so
  "before" and "after" come from the same instrument on the same socket.
- verificacao adicional: a second "after" run on a Twitch job claimed by the
  live supervisor (not by my harness) would remove the last doubt that the
  running tree picks up the change. Cost: one 39 h VOD fetch (~20 min) plus
  waiting for the queue to offer a Twitch row.
- checkboxes novas: run `self-audit-lint.sh` on the receipt before yield, and
  `watcher profile <pid>` against the process that owns the write, never the
  supervisor (0.2% of one core vs the child's 76%).
- review por outro subagente: sim-com-escopo — the FLAC consumer contract
  (`_probe_duration_sec`, `decode_audio`, `_decode_to_shards`) and the conftest
  reaper prefix list.
- gate-doubt:
  verde-de-verdade: the 192-passed run is real (192 selected, 1 skipped, 34 s),
  but `-k` selection means the fetch tests are a small slice and the byte cost
  is only asserted by the new argv check; my harness (`tmp/_wab_fixed.py`)
  prints, it does not assert — so before this change the "green" was
  pass-by-construction on the exact dimension that caused the stall. Named,
  and the argv assertion closes it.
  falta-no-gate: nothing asserts the *per-media-second byte budget* of a job,
  so a future format that is valid but larger (24-bit FLAC, 32,335 B/s) passes
  the argv check only if someone keeps `-sample_fmt s16`; and nothing asserts
  that the fetch's artifact survives the test-suite reaper (the conftest hole
  I fixed was found by observation, not by a test).
  gate-melhor: assert the declared ceiling arithmetically —
  `assert _FETCH_BYTES_PER_MEDIA_SEC <= 20_000` plus the argv assertions in the
  same test. Input that must leave it RED: `_FETCH_CODEC_ARGS = ["-c:a","flac",
  "-f","flac"]` with `_FETCH_BYTES_PER_MEDIA_SEC = 32_335` -> RED on the first
  line, and `["-f","wav"]` -> RED on the second.
- confianca: alta for the byte ratio (-48.2% measured three times on fixed
  media, two VODs) and for the consumer contract (real decode + real ASR);
  media for the machine-level latency (CDN and neighbour load moved between
  runs).
- nao verificado: the patched code inside the running API process (module
  already imported); an end-to-end Twitch job claimed by the live supervisor
  after the change; the cross-attempt resume a full VOD still lacks (a retry
  re-downloads from zero — needs a stable per-video dir outside %TEMP% and an
  HLS `-ss` seek measured against Twitch's nauth segments).
