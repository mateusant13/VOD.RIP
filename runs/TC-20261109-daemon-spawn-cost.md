# TC-20261109 — the background daemon's spawn must not cost a service-tree import

Status: done (working tree dirty, nothing committed)
Owner scope: `backend/background_server.py`, `backend/app.py` (`_spawn_detached_background`),
plus the mutex constant in `backend/services/hidden_spawn.py` and the two tests that
monkeypatched the old module-level import.

## CPU ceiling used

`py -3 -m watcher run --cpu 25 -- <cmd>` is **not installable on this box**:
`py -3 -m watcher --help` → `ModuleNotFoundError: No module named 'watcher'`, and the only
`watcher` on disk (`I:/!manager/scripts/watcher/watcher-tool.py`) is the READ-ONLY status
tool (`status|health|faults|events|sweep|held`), with no `run`/`--cpu` path
(`grep -rln -- "--cpu" I:/!manager/scripts` → only node_modules type stubs).
Substitute ceiling, stated as measured: every probe and child ran at
`BELOW_NORMAL_PRIORITY_CLASS` (`psutil.Process().nice(psutil.BELOW_NORMAL_PRIORITY_CLASS)`
at probe start; Windows children inherit it), and the daemon itself ran under
`hidden_spawn`'s own `JOB_OBJECT_CPU_RATE_CONTROL` cap (40 % of the machine,
`services/hidden_spawn.py:85`). No `watcher` %-cap was applied — the tool does not exist here.

## Before / after numbers

Instrument: `tmp/daemon_spawn_probe.py` — holds `Local\VOD.RIP.background-server` in the
probe process (the exact state a live daemon leaves), then
(a) `subprocess.call([python, backend/background_server.py])` timed externally and
(b) `import background_server` + `main()` timed in-process with
`psutil.Process().io_counters()` before/after (psutil imported outside the window).

| measurement | BEFORE (01:26 local) | AFTER (01:31 local) |
|---|---|---|
| child wall, plain spawn, mutex held | **0.240 s** (rc 0) | **0.089 s** (re-check after the docstring edits: 0.069 s; rc 0) |
| in-process `import background_server` + `main()` | 0.139 s | **0.011 s** (re-check: 0.010 s) |
| read bytes in that window | **3.82 MB** | **0.49 MB** |
| write bytes in that window | 0.00 MB | 0.00 MB |
| `import background_server` alone | 0.023 s / 0.69 MB | stdlib only |
| heartbeat-refusal path (scratch DB, fresh `background` heartbeat, no mutex) | 0.220 s / 0.192 s (two runs) | not reachable from the app (app-side probe) |

Cross-check from the production log: `2026-11-09 01:23:50,342 background daemon starting`
→ `01:23:53,109 ytdlp_guard warning` → `01:23:54,460 background daemon already running`
= **4.1 s** to reach a refusal, every one of the 114 recorded refusals.

Root of the 3.82 MB: `main()` began with `from services import archive_db`, which pulls the
service tree (and the `services.ytdlp_guard` import chain) *before* the mutex check.

## The guard is now the first statement

`backend/background_server.py:257` `def main()` → `:263` `if _singleton_mutex_held(): return 0`
(ctypes only, no `services` import, no log file opened). Before this change the order was
`from services import archive_db` → mkdir → mutex. `_singleton_mutex_held` is at
`:233`; its literal is now `MUTEX_NAME` at `:49` and must equal
`services.hidden_spawn.BACKGROUND_SERVER_MUTEX` (new test asserts it).

`backend/services/hidden_spawn.py:222` — `BACKGROUND_SERVER_MUTEX = r"Local\VOD.RIP.background-server"`.

## The redundant spawn is skipped at the caller

`backend/app.py:244` `_spawn_detached_background()`; the probe is at `:255-:263`:

```python
if hidden_spawn.mutex_exists(hidden_spawn.BACKGROUND_SERVER_MUTEX):
    logger.debug("background daemon already owns the machine — not spawning")
    return None
```

Spawn call site: `backend/app.py:1178` (lifespan, was `:1169` before this change).
Measured end-to-end at the spawn site: mutex held → returns `None` and **zero** new
`background_server.py` processes; mutex released → real spawn, daemon takes the mutex.

## Why the app boots ~45×/hour (caller loop, not the daemon)

- `node scripts/dev-all.mjs` (pid 26924 at measurement time) polls `backend/` every 1000 ms
  (`scripts/dev-all.mjs:1169`) and hot-reloads the API on any backend `.py` change
  (`:1275 reloadApi`, `:1220 watcherTimer`).
- `tmp/vodrip-devall-supervisor.log` shows the loop: `backend changed:
  backend\services\preview\session.py — reloading API` · `API reloaded` · same file
  changed again 0.1 s later, repeated at 4–10 s intervals (01:13–01:14 local and again
  01:28) while another agent edited that file. 45 boots/hour = 45 edits/restarts/hour.
- Each reload kills the daemon **even though the launcher orphans it**: `hidden_spawn.Popen`
  adopts the launcher into a `JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE` job and the daemon child
  inherits job membership. Probe `tmp/job_orphan_probe.py`: parent creates the job and
  spawns through the exact app launcher, then exits →
  `lines_at_parent_exit 0 lines_3s_later 0` → **KILLED_BY_JOB**.
  This contradicts `backend/app.py:131-137` ("tree-walk kills like dev-all's taskkill /T
  never reach the daemon") and the daemon's purpose of working while the app is closed.
  It is also the reason a fresh daemon boot (and its service start/stop churn) follows every
  reload. NOT changed here: the job was added 2026-11-07 (`hidden_spawn.py:63-70`) after a
  measured 33.8 MB/s runaway daemon, and reversing that tradeoff is a product decision, not
  a spawn-cost fix. Reported for the owner.

## Acceptance probe (tmp/daemon_accept_probe.py)

Scratch DBs under `tmp/_daemon_probe/`, later removed; phase 1 keeps `app-activity` fresh so
the daemon stays dormant (no services); phase 2 has no `app-activity` so the real loop takes
over.

```
spawn1_launcher_s 0.004
spawn1_daemon_pid 39116 mutex_held True
spawn2_refused_wall_s 0.084 rc 0
phase2_watching True phase2_pass_line True
PROBE_OK
```

- spawn #1 started the daemon and it held `Local\VOD.RIP.background-server`.
- spawn #2 was refused in **0.084 s** with **0.49 MB** read (the second number from
  `tmp/daemon_spawn_probe.py`, same mutex-held state) — the cheap refusal comes from
  `backend/background_server.py:263`.
- phase 2 pass line written by our instance and then stopped:
  `2026-11-09 01:28:51,483 INFO background_server: pass hygiene+retention: 3.0s read +6.8 MB write +7.0 MB (4.62 MB/s combined)`
  (cadence lowered for the run: `HYGIENE_EVERY_S=0`, `TICK_S=2`; the shipped 6 h timer would
  not fire in a brief run). It also logged `background daemon watching` and heartbeats, i.e.
  the TICK loop runs.
- Our instance and the POT server it started were stopped; state afterwards:
  `bg_mutex False`, `daemon processes []`, port 4416 closed (it was closed before the probe).
  The owner's daemon was not touched (none was running; the historical pid 47012 was already
  gone when measurement started).
- Side effect, stated: the take-over phase ran the real scheduler/chat-capture services for
  ~13 s against the scratch DB (real network reads, no writes outside the scratch DB).

## What still works (verified)

- `py -3 -m py_compile backend/background_server.py backend/app.py` → exit 0.
- `py -3 -m pytest tests/test_worker_sup_no_boot_storm.py tests/test_background_pass_metrics.py -q`
  → **16 passed** (includes the new `test_the_background_mutex_name_matches_the_app_probe`).
- Genuine first spawn unchanged: phase 1 and the app-site probe both started a real daemon
  that took the mutex and logged `background daemon watching`.
- The app boot spawn of the real app after the edits (01:29:11) logged
  `background daemon starting` → `background daemon watching` normally.

## Files touched

- `backend/background_server.py` — mutex constant, stdlib-only module scope, guard first in `main()`, `hidden_spawn` imported where used.
- `backend/app.py` — mutex probe in `_spawn_detached_background`.
- `backend/services/hidden_spawn.py` — `BACKGROUND_SERVER_MUTEX` next to `WORKER_SERVER_MUTEX`.
- `backend/tests/test_worker_sup_no_boot_storm.py` — patch the real `services.hidden_spawn` module (import is now local) + the name-match test.
- throwaway probes: `tmp/daemon_spawn_probe.py`, `tmp/daemon_accept_probe.py`, `tmp/job_orphan_probe.py` (+ its `tmp/_job_probe*` leftovers).

## CACHE/PRICE

```
## CACHE/PRICE
- task/agent: DaemonSpawnCost
- source: G:\env-data\superharness\usage_telemetry\model-usage.jsonl
- cache: read=UNKNOWN — cache-read field absent or invalid on one or more matched usage rows write=UNKNOWN — cache-write field absent or invalid on one or more matched usage rows hit=UNKNOWN — input/cache-read denominator incomplete or zero; universe: 0 usage rows from G:\env-data\superharness\usage_telemetry\model-usage.jsonl; instrument: scripts/cache-task-report.sh
- price: UNKNOWN — cost field absent or invalid on one or more matched usage rows; no complete total or rate card available; UNKNOWN — no usage rows matched, so there is no price to partition
- when-failed: UNKNOWN — no ledger break row attributable to this task: 1831 provider-request (kind=call) prefix-break rows exist, 0 attributable to keys ['DaemonSpawnCost']; this task's identity matches no ledger row; agent_id is present on 26538 of 105775 ledger rows and on every row written since 2026-09-21T20:45:15.452000+00:00 (state=KEY-ABSENT; population: 0 of 105775 ledger rows carry this identity; window: UNKNOWN — ts_unix_ms absent on the rows in scope; key: agent_id/session_id in the SH ledger)
- where-failed: UNKNOWN — no ledger break row attributable to this task: 1831 provider-request (kind=call) prefix-break rows exist, 0 attributable to keys ['DaemonSpawnCost']; this task's identity matches no ledger row; agent_id is present on 26538 of 105775 ledger rows and on every row written since 2026-09-21T20:45:15.452000+00:00 (state=KEY-ABSENT; population: 0 of 105775 ledger rows carry this identity; window: UNKNOWN — ts_unix_ms absent on the rows in scope; key: agent_id/session_id in the SH ledger)
- report generated_at: 2026-11-09T04:32:29.796348+00:00
- usage rows: 0
- model + route: UNKNOWN — no provider usage rows matched
- input tokens: UNKNOWN — input field absent or invalid on one or more matched usage rows
- output tokens: UNKNOWN — output field absent or invalid on one or more matched usage rows
- cache-read tokens: UNKNOWN — cache-read field absent or invalid on one or more matched usage rows
- cache-write tokens: UNKNOWN — cache-write field absent or invalid on one or more matched usage rows
- hit ratio: UNKNOWN — input/cache-read denominator incomplete or zero
- cost: UNKNOWN — cost field absent or invalid on one or more matched usage rows; no complete total or rate card available
- price partition: UNKNOWN — no usage rows matched, so there is no price to partition
- prefix breaks: UNKNOWN — no ledger break row attributable to this task: 1831 provider-request (kind=call) prefix-break rows exist, 0 attributable to keys ['DaemonSpawnCost']; this task's identity matches no ledger row; agent_id is present on 26538 of 105775 ledger rows and on every row written since 2026-09-21T20:45:15.452000+00:00 (state=KEY-ABSENT; population: 0 of 105775 ledger rows carry this identity; window: UNKNOWN — ts_unix_ms absent on the rows in scope; key: agent_id/session_id in the SH ledger)
- WHEN / WHERE failed:
UNKNOWN — no ledger break row attributable to this task: 1831 provider-request (kind=call) prefix-break rows exist, 0 attributable to keys ['DaemonSpawnCost']; this task's identity matches no ledger row; agent_id is present on 26538 of 105775 ledger rows and on every row written since 2026-09-21T20:45:15.452000+00:00 (state=KEY-ABSENT; population: 0 of 105775 ledger rows carry this identity; window: UNKNOWN — ts_unix_ms absent on the rows in scope; key: agent_id/session_id in the SH ledger)
- verdict: UNKNOWN — no task-level acceptance verdict is stored; ratio is descriptive, not a prefix-stability decision
```

## SELF-AUDIT

- **protocolos em falta** — the mandated CPU-ceiling tool (`python -m watcher run --cpu 25`)
  does not exist on this box; I substituted BELOW_NORMAL priority and said so instead of
  pretending a %-cap. Would do: raise the missing tool to Main once, rather than
  re-discovering it per task.
- **verificacao adicional** — the app-side probe was verified by importing `app` and calling
  `_spawn_detached_background()` with and without the mutex (done). A cheaper extra check
  would be a conftest-level unit test of `_spawn_detached_background` returning `None` when
  `mutex_exists` is True; it costs one monkeypatch and would have run in the suite.
- **checkboxes novas** — for every "cheap refusal" claim, assert both wall time AND read
  bytes from the same run (`psutil.io_counters` around import+main); a wall-time-only claim
  would have missed that 3.8 MB of the 0.24 s was import IO.
- **review por outro subagente** — sim-com-escopo: review the job-object/kill-on-close
  contradiction (daemon cannot survive an app reload) before anyone "fixes" it by reverting
  the job.
- **gate-doubt** —
  - `verde-de-verdade:` the 16 passed pytest run is real but narrow — it exercises the two
    tests' monkeypatched paths, not a live app boot; the live proof is the app-site probe
    (zero new processes with the mutex held) and the phase-1/phase-2 runs above.
  - `falta-no-gate:` nothing checks that a refused *daemon spawn* stays under a cost budget;
    a future import at module scope of `background_server.py` would silently restore 3.8 MB
    per app boot and no test would go red.
  - `gate-melhor:` `py -3 tmp/daemon_spawn_probe.py` (keep it checked in) asserting
    `child_wall_s < 0.2` and `read_MB < 1.0` — it goes RED if a `services` import returns to
    module scope (observed BEFORE: 0.240 s / 3.82 MB).
- **confianca** — alta on the cost cut (same instrument before/after, two independent
  probes); media on the "why 45 boots/hour" chain (log + supervisor log + job probe, but the
  historical 114 refusals predate the job semantics being this strict).
- **nao verificado** — no frozen-EXE (`--background-server-launch`) spawn was exercised; the
  probe path is the same `mutex_exists` call, but that branch was not run.
