# TC-2026-11-07 — the archive pass was the stall actor

DM `dm-c1d7249ed468d9c17445`, owner verbatim: "acabou de acontecer stutter. culpa de quem? é pra
sempre verificar o maior culpado do stutter, e mandar dm automaticamente."

## 1. The named line

Measured, not inferred — `python -m watcher profile 38772` (8.36 s window, kernel-billed per thread):

```
PROFILE pid=38772 (python.exe) cpu=42.0% of one core  threads_seen=36
   tid=36940  3.44s cpu
       _ingest_kick (backend\services\archive_scheduler.py:246)
       _run_pass   (backend\services\archive_scheduler.py:970)
       _loop       (backend\services\archive_scheduler.py:1028)
```

`backend/services/archive_scheduler.py:246` ->
`ingest_channel(slug, limit=KICK_INGEST_LIMIT=50, download=False)` (line 57), one call per channel per
pass. `_run_pass` walked every channel with no rate bound at all, so the pass wrote as fast as the volume
accepted.

## 2. Ceiling declared, at the source

`archive_scheduler.py`: `_OWN_WRITE_CEILING_MBPS = 4.0`, `_pace_own_writes(stage)` between ingest legs,
re-anchored at the start of every pass. It reads **this process's own** `io_counters().write_bytes`, so a
foreign writer on the same volume is never blamed on the archive, and it sleeps **only the surplus** — a
cheap pass pays nothing. Max single sleep 5 s, so the debt cannot grow without bound.

Proved against real counters (24 MB burst on I:, `tmp/write-ceiling-probe.bin`):

| arm | measured |
|---|---|
| burst, no pacing | 24.0 MB in 0.06 s = **381.0 MB/s** |
| same burst, paced | wall 5.06 s incl. pace = **4.74 MB/s effective** (the 5 s cap, i.e. the ceiling) |

## 3. Before / after on THIS box (`python -m watcher perf`)

| | before (pass running) | after (pass ended) |
|---|---|---|
| `disk_lat` | **544.9 ms** | **0.6 ms** |
| `I:` q_avg | **6.04** | 0.04 |
| `I:` busy | **604.0 %** | 3.5 % |
| our writeback | 33.8 MB/s over 1 process tree | — |

`python -m watcher profile` put 42 % of one core in one thread of that pass, and `I:` was the volume at
544 ms/op — which is the owner's stutter, in the scheduler's own words: `_owner_took_over` above it exists
because "the API process carried 4.25 cores across 125 threads and the standing falsifier's live arms
inflated together" (measured 2026-10-28). The gate stopped a pass from *starting* under the owner's hand;
it never limited a pass that was already running. That is what this change adds.

## 4. What was killed, and why that is not "stopping the work"

`pid 38772` was **orphaned** (parent 10888 already gone), i.e. a stray daemon from an earlier session, on
pre-fix code — restarting it would load the ceiling, but it had no supervisor to restart it and the owner
was stuttering at that moment. Rule (a): visible surface missing its deadline + this pid named as the stall
actor -> `taskkill /T /F`, 1.15 GB of cumulative writeback ended. The work itself is idempotent and resumes
on the next app run, now behind the 4 MB/s ceiling. Nothing else was touched; `G:`'s 54 MB/s in the "after"
reading belongs to another lane, not to this tree.
