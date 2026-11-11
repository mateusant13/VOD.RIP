---
dm: dm-ff57bc23cfaee12f5e15
lane: vodrip
pid: python.exe(20780) = backend/worker_server.py
status: answered
---

## Re-measured first, per the DM's own instruction

```
python -m watcher profile 20780
PROFILE pid=20780 (python.exe) window=9.15s cpu=1.4% of one core = 0.01 cores
        = 0.1% of the machine (20 logical cores) threads_seen=14
        tid=19112 0.12s cpu
```

`cpu times pcputimes(user=25.6, system=291.2, children_user=0.0, children_system=0.0)`,
12 threads, children at this moment `python.exe(31380)` and `ffmpeg.exe(33432)`.
**The spike is gone**: 0.1 % of the machine, not 8 %. The episode's 8 % = ~1.6
cores over 3 processes, and the work behind it is named in this tree's own log:
`twitch/2925769369`, a **3.3 h** row, one pull in flight with one ffmpeg
(`backend/logs/worker.log`, 13:42-13:47).

## The half that is NOT this tree

`creation` is box-wide and the DM's own creator list names the parents:
`bun.exe(33680) x5` and `bun.exe(26012) x2` are the pi agent (my own harness, not
vodrip's code) and `msedge.exe(49632) x4` is `H:\!gravador`'s headless capture.
While I measured, the box read `cpu=90.1%` with the top processes being
`deadlock.exe` (13.2 %, the owner's game), `python.exe(17704)` (5.2 %),
`python.exe(25956)` (4.3 %, io 4.99 MB/s) and `python.exe(33200)` (2.8 %, 2.91 GB
commit, 11.95 MB/s) - other projects' scanners. Disk was idle
(`I: busy 2.9% lat 1.88ms`, `H: busy 4.4% lat 1.01ms`) and process creation was
`1.80/s` sustained 0.0 s.

## What I found in my own tree and cut (file:line)

`backend/services/archive_transcribe.py:1769` - the ceiling from the previous DM
(`_LONG_ROW_SEC`, one long row at a time) was working, but it announced itself
**once per fill tick**: 19 identical lines in five minutes
(`backend/logs/worker.log` 13:42:05 ... 13:46:35) and the same register all
afternoon. Information, not events. Now `_hold_log_due()` (same file, above
`_pull_drain_cooling`) logs one line per row per `_HOLD_LOG_COOL_S = 600`, and the
LANE STILL HOLDS - proven by
`tests/test_transcribe_pull_drain.py::test_the_hold_line_is_logged_once_per_window_not_once_per_tick`
(5 fills, exactly 1 line) - `12 passed`.

## Ceiling, declared before the job

Every command this lane ran today went through
`PYTHONPATH=I:/!watcher python -m watcher run --cpu 25 -- <cmd>`; the tests and
the gate runs above are under that cap and were never overlapped with a second
heavy job. The product's own work is never capped (threads/read-rate untouched).

## Not cut, and why

The pull itself: a 3.3 h row is legitimate archive work, admitted one at a time
by the ceiling above. Cutting its threads would be capping the product's work,
which the owner forbids; the cheaper lever is the drain's cadence, and the only
inflation I measured was the log line, now cooled.
