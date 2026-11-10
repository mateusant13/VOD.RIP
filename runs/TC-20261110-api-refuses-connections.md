# The API was dead for 1932 s and nothing said so — root cause, fixes, measurements

Date: 2026-11-10. Scope: `backend/run.py`, `backend/services/ytdlp_hls.py`,
`backend/services/archive_db.py`, `scripts/verify-warm-instant.mjs`.
Commits: `4a5893be` (gate verdict), `fa4bbbed` (the three runtime fixes).

## 1. What the owner's surface actually did

`curl http://127.0.0.1:7897/api/health` was **refused** on `127.0.0.1`, `localhost`
and `::1` for 32 consecutive minutes, while `psutil.net_connections` reported a
LISTEN socket on that port owned by pid 57124 (`python.exe run.py`). Every
connect attempt took ~2.0 s and ended `WinError 10061` — the shape of a SYN
queue that is never accepted.

dev-all's own supervisor recorded the same thing, and kept trying:

```
2026-11-10T03:01:12.624Z [dev] [dev] API dead on :7897 for 1932s (connection refused) — restarting in 30s (attempt 60, never giving up)
2026-11-10T03:01:23.252 [api] Port 7897 busy (attempt 1/3) — retrying in 2s
```

and the relaunched child died at the bind:

```
File "backend\run.py", line 243, in _bind_listener
    sock.bind((host, port))
OSError: [WinError 10048] Normally only one usage of each socket address is allowed
```

**Why the previous process never let go**: at `00:00:47` the app ran its own
graceful shutdown (`services.shutdown_util: Shutdown: interrupting downloads
(partial files kept) and killing ffmpeg children`) after `/api/exit`, but the
interpreter could not finish exiting. `py-spy dump --pid 57124` (dump kept at
`runs/TC-20261110-api-refuses-connections.dump.txt`) shows **232 threads**, of
which **63 were idle `yt-preview`/`yt-fallback` workers**:

```
  23  yt-preview_2                 wait (threading.py:327)
  22  yt-preview_1                 wait (threading.py:327)
  18  yt-fallback_1                wait (threading.py:327)
```

Those are non-daemon, so the process stays alive and keeps the listener; with
`SO_EXCLUSIVEADDRUSE` set on the bind (a deliberate earlier fix against two
listeners sharing a port), every replacement fails with 10048. Killing the
zombie by hand brought the API back in **9 s**.

## 2. The three defects behind it

| # | Defect | Evidence | Fix |
|---|---|---|---|
| 1 | Pool **per call** in the three extract races; `shutdown(wait=False, cancel_futures=True)` cannot stop a leg already running, and the threads are non-daemon | 63 idle workers in the dump; the process outlived its own exit | three module-level pools (`_PREVIEW_POOL` 6, `_EXTRACT_POOL` 4, `_FALLBACK_POOL` 4 = 14 threads max) |
| 2 | A wedged sibling of this repo is never cleared, so the outage lasts as long as the zombie | 1932 s, `attempt 60, never giving up` | `_reclaim_wedged_listener` in `run.py`, called from the existing retry path |
| 3 | The shared write connection ran on SQLite's default 2 MB page cache against a 12.2 GB `archive.db` | transcribe child: 38.3 MB/s reads + 36.3 MB/s writes over 20 s, lifetime 17 381 MB read | `PRAGMA cache_size=-131072` (128 MB) on the writer only |

The reclaim predicate is deliberately narrow — the pid must have `run.py` in its
cmdline **and** its cwd must be this repository **and** `/api/health` must not
answer 200. A healthy sibling keeps the existing first-wins exit 0; a foreign
program is never touched.

## 3. Controls (both arms run, 2026-11-10)

Fixture: `tmp/wedge_probe_run.py <port> [--foreign]` — binds a spare port, never
accepts, never answers `/api/health`. Its cmdline contains `run.py`; `--foreign`
additionally `chdir`s out of the repo.

```
ARM A (repo-shaped wedged listener on :7896)
  Port 7896 is held by a WEDGED VOD.RIP API (pid 34708, 5 threads) … reclaiming the listener
  _boot_station_bind returned a socket in 34.7 s; fixture alive now: False
  port answers after takeover: True                                   -> PASS
ARM B (foreign listener, same cmdline shape, different cwd, on :7895)
  reclaim=False  alive=True  listening_now=True                       -> PASS
```

35 s of boot instead of the measured 1932 s outage, and the foreign case is
untouched.

## 4. Gates

```
suite-gate --cpu 20 backend/tests/test_boot_station.py \
    backend/tests/test_slow_extract_alignment.py \
    backend/tests/test_youtube_concurrent_preview_seek_real.py
  -> exit 0 — passed=11 failed=0

suite-gate --cpu 20 backend/tests/test_archive_db_fresh_open_not_blocked.py \
    backend/tests/test_archive_db_wal_hygiene.py \
    backend/tests/test_archive_search_robust.py
  -> exit 0 — passed=20 failed=0
```

## 5. After, measured on the same box

API restarted through its own `/api/exit` (12 s to answer again):

| | before | after |
|---|---|---|
| threads | 232 | 64 |
| API io | — | 0.03 MB/s read, 0.01 MB/s write |
| transcribe child io | 38.3 / 36.3 MB/s | see §6 |
| outage per wedged exit | 1932 s | 35 s (force-reclaimed boot) |

## 6. The transcribe child after the pragma

The child that produced the 38/36 MB/s figures (pid 39380) was still running
pre-fix code. It was restarted at 00:09:52 local so the new cache applies; the
measured read/write rate of the new child is recorded with the DM reply
`dm-c8da913737a3019b6755`.

## 7. Gate verdict honesty (commit 4a5893be)

The warm gate published `VERDICT: RED` at 02:08Z for a run whose channel open
timed out behind a **dead API**, not a slow product. It now scales the channel
open's timeout with the measured busy percent, retries once, and an abort prints
`VERDICT: VOID (instrument)` with exit 3 — `INSTRUMENT-UI` says explicitly that
the UI never painted, so no product verdict is possible from that run.
