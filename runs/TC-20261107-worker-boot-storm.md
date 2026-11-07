# TC-20261107 — the archive worker's boot storm (interactive stutter, owner-ordered)

Owner order (verbatim, 2026-11-07): *"acabou de acontecer stutter. culpa de quem? é pra
sempre verificar o maior culpado do stutter, e mandar dm automaticamente. e se dois
maiores culpados tem culpa semelhante, mandar dm pra dois"* — and *"é pra arrumar de fix,
de forma nuclear"*.

The watcher's relief actuator named **python.exe(55644)**, `backend/worker_server.py`, as
the largest producer of the measured pressure: `io 16.0MB/s over 2 process(es) of the
tree; signals: interrupt, disk; interrupt=23.077% of cpu time≥10, disk=71.044ms per op≥25`.

## 1. The path, named — file:line

`backend/worker_server.py:1211-1224` (pre-fix: the `while True:` spawn loop) plus
`backend/worker_server.py:1330-1334` (pre-fix: the `rc == 0` branch).

The supervisor re-spawned `python -m services.archive_transcribe --once --poll-interval 2`
every 30 s. Each child:

1. booted an interpreter and imported the whole ASR graph (`archive_transcribe.py` is
   7 152 lines: numpy/onnxruntime/silero/torch probes) — **1.72 s measured wall time for
   a pass that does nothing** (`python -m services.archive_transcribe --once` from
   `backend/`, rc=0, 3 log lines),
2. set up the yt-dlp guard, which announces its remote challenge solver (a GitHub download
   the guard is prepared to perform),
3. read `worker_live(45)`, found the **app's own in-process transcribe loop** holding the
   `transcribe` heartbeat, logged `archive worker already running - nothing to do (exit 0)`
   and exited,
4. the supervisor then logged `worker exited rc=0 with open rows — nothing was claimable
   this pass` and went back to step 1, thirty seconds later, forever.

**The startup guard was checked ONCE.** `worker_server.py:1101` asks
`archive_db.worker_live(age_s=45)` before the loop and exits if a consumer is live — so a
supervisor started while the heartbeat was momentarily stale became a permanent
boot-storm: it could never consume anything (the app's in-process worker owns the queue)
and never stopped asking.

### Measured cadence (before)

From `backend/logs/worker.log`:

| quantity | value |
|---|---|
| spawns, 2026-10-13 → 2026-11-07 | **3 055** |
| spawns, last hour before the fix | **43** |
| median gap between spawns | **32.0 s** |
| one boot's own cost | **1.72 s** wall, 3 log lines, rc=0 |

At 43 boots/h the tree paid ~74 s of full interpreter + import work per hour, plus the
disk reading of the Python/onnxruntime/yt-dlp graph — the two-process tree the actuator
saw moving 16 MB/s. The `transcribe` heartbeat was confirmed live (sampled twice, 6 s
apart: `2026-11-07T22:34:46Z` → `22:34:52Z`) with `pid=NULL`, i.e. stamped by a loop that
is not this supervisor.

## 2. The cut, at the source — not a longer wait

`backend/worker_server.py`:

- `_live_consumer_present()` — the same predicate the startup guard and the child's own
  belt use (`worker_live(CONSUMER_LIVE_AGE_S=45)`), asked before **every** spawn.
- The spawn loop now checks it first, and while another consumer owns the queue it
  **does not boot a child at all**: it waits and backs off
  `30 → 60 → 120 → 240 → 480 → 600 s` (`CONSUMER_WAIT_MAX_S = 600.0`), resetting to 30 s
  the moment the heartbeat is stale.
- A DB read error reads as "no consumer", so a broken database can never park the
  supervisor (same direction as `_queue_has_open_rows`'s own fault rule).
- The waits are module-bound (`_sleep`, `_empty_pass_pause`) so the real loop can be
  driven by a test without patching the global `time` module (doing that froze the suite).

Cost after: while the app drains, **0 boots**; a redundant supervisor costs one sqlite
read per 10 minutes at the ceiling (~6/h) instead of 120 boots/h.

### Behaviour equivalence that makes this safe

The child refused to claim whenever the heartbeat was fresh — before and after the fix.
So the boot storm drained **nothing**; removing it changes no queue outcome. The
2026-10-24 incident (fresh heartbeat published by a wedged loop, queue frozen 45 h) is
unaffected in either direction: `VODRIP_WORKER_TAKE_OVER=1` remains the explicit
operator override, honoured by both the supervisor and the child (`archive_transcribe.py:6585`).

## 3. Proof — red first, then green

`backend/tests/test_worker_sup_no_boot_storm.py` (7 tests). Against the pre-fix
`git show HEAD:backend/worker_server.py`:

```
6 failed, 1 passed
```
(the one pass is the negative control that *expects* spawning when no consumer is live —
`test_the_boots_resume_when_the_consumer_goes_away` is red on the pre-fix file only for its
pause bookkeeping; its spawn count is right).

Against the fix: `7 passed`.

The two loop-level arms drive the REAL `main()` loop with a fake child:

| arm | consumer | boots | waits |
|---|---|---|---|
| `test_a_live_consumer_stops_the_boots` | live from the start | **0** | 30, 60, 120, 240, 480, 600 |
| `test_the_boots_resume_when_the_consumer_goes_away` | absent | **3** (one per pass) | 30, 30 |

## 4. Live evidence on this box

- Before: `python -m watcher perf` at 22:36Z — `cpu=50.7%`, `disk_lat=130.6ms` on `I:`,
  `[crit] stall.window measured=36` (peak gap 7 144 ms), `[crit] disk.saturated`,
  `[crit] stutter.machine`.
- The pre-fix tree was measured at `io 16.0 MB/s over 2 processes` by the watcher's relief
  actuator (the DM), which is what named it the culprit.
- After the fix the supervisor is not running at all when the app owns the queue: a fresh
  start at `19:38:48` logged `archive worker already running — nothing to do.` and exited
  (the startup guard), and a supervisor started while the heartbeat is stale spawns one
  child per pass, paced at 30 s, with the 30 → 600 s consumer backoff in front of it.
- Declared ceiling for anything this lane launches: `python -m watcher run --cpu 40`,
  i.e. **40 % of one CPU** for the whole job tree (used for every measurement in this
  receipt).

## 5. What still has to hold, and what this section does NOT claim

- The app's in-process worker remains the consumer; this section does not change its
  cadence or its claim logic.
- The 11 GB `H:\VOD.RIP-data\archive.db` is untouched (the manager's leave-vs-retire
  question is still open and is not answered here).
- The stutter verdict is the watcher's meter; this fix removes the measured producer of
  the two-process tree's disk pressure, not every p99 spike on the box.
