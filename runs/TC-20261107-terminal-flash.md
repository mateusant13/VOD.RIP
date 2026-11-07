# TC-20261107 — terminals painting on the owner's screen

Owner, verbatim (three complaints, same day): *"to vendo terminal dar pop up, DE NOVO, na
minha tela"*, *"essa frequencia do terminal, mesmo se fosse background, ta retardada"*,
*"de onde vem essa merda?"*.

## What painted

`nvidia-smi.exe` children of `python run.py`. Windows Terminal is the default terminal host on
this box, so every console child without a hidden launcher allocated a tab, took the foreground
and died in 0.28–0.78 s. Watcher journal: 47 windows in 60 min, median gap 6.6 s, minimum 3.8 s.

## Sites, fixed

| file:line | before | after |
|---|---|---|
| `backend/services/resource_governor.py:289` | `sp.run(["nvidia-smi", ...])` — no creationflags, on a 1 s ticker behind a 5 s cache | `subprocess.run(..., **_hidden_spawn_kwargs())`, `_NVIDIA_SMI_TTL_S` 5.0 → 30.0 |
| `backend/services/archive_transcribe.py` (4 nvidia-smi calls) | mixed: two hidden, probe had no TTL at all | all four through `_hidden_probe_kwargs()`, `_real_gpu_info` cached 30 s, `_gpu_free_vram_bytes` 5 s → 30 s |

`_hidden_spawn_kwargs()` = `CREATE_NO_WINDOW` (0x08000000) **plus** `STARTUPINFO` with
`STARTF_USESHOWWINDOW` and `wShowWindow = SW_HIDE`. `CREATE_NO_WINDOW` alone still allocates a
console; on a Windows Terminal host that allocation paints.

## Measurement (deterministic, not sampled)

Monkeypatched `subprocess.run` counter inside the governor, 35 s of 0.5 s ticks:

- **70 probe calls → 2 spawns** (30 s TTL). At the old 5 s TTL the same 70 calls produce **14**.
- Both spawns carry `creationflags` and `startupinfo` in their kwargs (printed, asserted).
- `_nvidia_smi_snapshot()` still answers: `{'util': 0.06, 'vram': (17094934528, 10910433280)}`.

Sampling a 0.3 s-lived process once a second proves nothing, so the counter is the instrument.

## The instrument, and its controls

`scripts/console_flash_probe.py` walks every top-level window 5×/s, resolves the owning image,
and counts only windows that did **not** exist when the watch started - the user's own terminal is
a `CASCADIA_HOSTING_WINDOW_CLASS` window visible the whole time, so counting *visible* console
windows reports a permanent false positive (measured: 2 "hits" on an idle box).

Controls, both run from a **console-less parent** (`DETACHED_PROCESS`, which is how the packaged
launcher starts), three `cmd.exe` children each:

| arm | new windows | detail |
|---|---|---|
| unhidden | **6** | 3× `CASCADIA_HOSTING_WINDOW_CLASS` on `WindowsTerminal.exe` **foreground=True**, 3× `PseudoConsoleWindow` on `cmd.exe` |
| hidden (`CREATE_NO_WINDOW` + `SW_HIDE`) | **0** | nothing painted |

That is the owner's signature reproduced and then killed, in the same instrument. A positive
control that stays at zero is a broken ruler, so both arms are required.

## Class fix in flight

An AST sweep of `backend/**/*.py` (tests excluded) lists **53** subprocess call sites without
`creationflags`. Suite 3 (`HiddenSpawnClassFix`) is migrating them onto one
`backend/services/hidden_spawn.py` with a permanent test; exempted sites must be named with a
reason, never silently skipped.

## Commits

- `75613026` — nvidia-smi children cannot paint a window, and probe every 30 s not 5
- `96f3c55c` — nvidia-smi probe gets a TTL too; panns import guarded
- `e998f070` — resource_governor: the nvidia-smi probe cannot paint a window, reads every 30 s

## The fourth complaint was not this repo

`dm-deb2900b4d0724e6ba98` attributed a `cmd.exe(12748)` popup to this pane because the child's cwd
was this repo. The chain in the row itself says otherwise:

```
cmd.exe(12748)  cmd /c G:\Temp\rht-38955102-705547.cmd
  <- pythonw.exe(34424) <- wscript.exe(34856) <- svchost.exe(2616) <- services.exe
window class = Xaml_WindowedPopupClass, lifetime 4.09 s, popup=True, foreground=False
```

The `.cmd` writes `RHT_EXEC_MARKER` and calls
`I:\!produtos202608\BrandOps\dashboard\scripts\brandops-dashboard-task.cmd` — that marker is the
contract of `I:\!manager\scripts\run-hidden-task.vbs`, so the launcher is the manager's hidden-task
shim, and the popup is a XAML/WPF window, not a console host class. Answer filed at
`I:\!manager\state\herdr-inbox\reply-dm-deb2900b4d0724e6ba98.md`.

Lanes opened for the class, per the owner's "nuclear" order: `RhtShimAudit` (the shim and its
child), `VodripSpawnAudit` (this tree's node/ps1/cmd/workflow launches), `HiddenSpawnClassFix`
(the Python backend's 53 sites). A row keyed on cwd cannot separate a scheduled task from the
repo it happens to have started in; the ancestor chain can.

## The class, by language (all measured)

| surface | sites | fix |
|---|---|---|
| `backend/**/*.py` | 53 unsuppressed of 74 | `backend/services/hidden_spawn.py`, one helper, migrating lane |
| `scripts/`, `tools/` node | 16 | `scripts/lib/hidden-exec.mjs` (no string-command helper: `exec` routes through `cmd.exe`) |
| `scripts/`, `tools/` python | 15 | `scripts/lib/hidden_exec.py` |
| `scripts/` PowerShell | 32 | `scripts/lib/HiddenProcess.ps1` (`CreateNoWindow`, correct argv quoting) |

Found and removed rather than hidden: `cmd /c mklink /J` in `wt-new.ps1` (`New-Item -ItemType Junction`
needs no process at all). Found and kept: `scripts/observability/probe.py` spawns `netstat` every 20 s —
hidden now, deliberately *not* cached, because that pid **is** the restart detector.

## `-WindowStyle Hidden` is not an exemption (controlled pair)

Both arms from a console-less (`DETACHED_PROCESS`) parent; instrument = `console_flash_probe.py`.

| arm | new windows |
|---|---|
| `powershell.exe … -WindowStyle Hidden -Command …` | **2**: `PseudoConsoleWindow` on powershell.exe + `CASCADIA_HOSTING_WINDOW_CLASS` on `WindowsTerminal.exe` **foreground=True** |
| `wscript.exe //B //Nologo launcher.vbs` → `Run "powershell … -File x.ps1", 0, False` | **0**, and the target still ran |

PowerShell applies `-WindowStyle Hidden` after the console host exists; `wscript.exe` is PE subsystem 2 and
has no console to allocate. The `\VodripAgentKill` task action, `verify-agent-elevation.ps1`'s temporary
task and `build-install.ps1`'s smoke test were all three moved off the console-image shape (commit
`e0d61cc7`).

## Two attribution errors in the watcher rows, with evidence

- `dm-deb2900b4d0724e6ba98` (`cmd.exe`): the RHT shim chain, and `Xaml_WindowedPopupClass` measured as
  `explorer.exe`'s class — not a console window at all. The shim already spawns with `CREATE_NO_WINDOW`
  (`run-hidden-task.vbs:384` → `hidden-spawn.py:120`).
- `dm-dcf929880d534085cd02` / `dm-304a353755a1a58c884f` (`nvidia-smi`): genuinely this repo.

Both false rows keyed on the child's **cwd**, which a scheduled task inherits from wherever its `.cmd`
started. Identity (window pid → image → ancestors) is the only admissible key.

## Measurement defect found on the way (worse than a window)

`scripts/workspace-status.ps1` parsed dot-decimal JSON under the ambient `pt-BR` culture, where `.` is a
thousands separator: every latency it has ever printed on this box was **10x too large** (`30` → `300`,
`900` → `9000`). Pinned to `NumberStyles.Float` + `InvariantCulture`; its own suite goes from 66/68 with
those two failures to **passed 68 / failed 0** (commit `1c509ad8`).

## Exit traps: a hidden child is now a child that dies with us

Same investigation, second finding: `background_server.py` **pid 38772** was still writing 33.8 MB/s
while its parent (10888) had already exited. It is invisible to every tree-kill, because the tree that
would have contained it no longer exists — that pass was only found because the owner reported a stutter.

Two guards, both loaded end to end:

| side | file | proof |
|---|---|---|
| python | `scripts/lib/orphan_guard.py` | self-check with real processes: kills exactly the live registered child, idempotent, never touches a stranger, refuses a stale `create_time` |
| node | `scripts/lib/hidden-exec.mjs` (`hiddenSpawn` + `detached`) | node spawns a 120 s detached child, exits rc=0, child gone 0.1 s later |

The node half also cost a run to get right: an `exit` listener alone keeps a handle referenced, so node
never returned (measured: 60 s timeout with the child still alive). `unref()` after registering is what
makes the parent exit promptly **and** the sweep still run.

### The exit trap needed a third arm: `TerminateProcess` runs no handler

The `atexit` arm above was proved the honest way — normal exit, child gone. It is **not** the whole
story, and cancelling my own daemon proved it: `taskkill /F` (and a job cancel, same `TerminateProcess`)
runs no `atexit`, no `SIGTERM` handler, nothing. Measured aftermath: the daemon went, its
`worker_server.py` child (pid 35868) kept running as an orphan — exactly the defect the guard exists for,
reproduced by the tool meant to prevent it.

The OS-level answer is a **job object**, and it now lives in `backend/services/hidden_spawn.py`, so all 77
sites inherit it: `CreateJobObjectW` + `JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE`, every `Popen` assigned via
`adopt()`. The job's last handle closes when the process dies *by any means*, including
`TerminateProcess`.

| arm (parent hard-killed with `taskkill /F`) | child after |
|---|---|
| control: plain `subprocess.Popen` | **alive** |
| `hidden_spawn.Popen` (job object) | **dead** |

That pair is the whole point: without the control the second row proves nothing.

## Verification log (what was run, and one failure caused by how I ran it)

| check | result |
|---|---|
| `pytest backend/tests/test_hidden_spawn.py` | 6 passed (absolute rule: no raw spawn is exempt, negative-controlled) |
| `-k "asr or transcribe or ytdlp or preview or pot or worker or gpu"` | 78 passed, 1 failed |
| that failure, rerun **alone** | **passed in 10.45 s** |
| 15-minute clean-window watch, daemon + 2 worker shards live | `VERDICT: CLEAN - no console window painted` |
| `scripts/lib/orphan_guard.py` self-check | OK |
| node detached guard | node exits rc=0, child gone |
| job object (backend + scripts) | parent hard-killed: plain `Popen` child **alive**, job child **dead** |

The one failure was `test_wedged_child_is_killed_within_the_bound_and_is_really_gone`
("kill took 40.7s — not bounded"), and it happened because I ran **two pytest suites at
once** — the exact thing the owner's stutter rule forbids. Alone it takes 10 s. Recording it
rather than hiding it: a bounded-kill assertion is a latency assertion, and latency
assertions are only meaningful when the box is not being saturated by the person measuring.

## Found on the way out: pytest could not start in this repo at all

Completing the verification hit a wall that had nothing to do with spawns:

```
ImportError: Error importing plugin "tests.impact_plugin": No module named 'tests.impact_plugin'
```

before a single test was collected — every `pytest` invocation, from either cwd. The conftest already
did `sys.path.insert(0, backend)`, which is not enough: once a `tests` namespace exists (an editable
install of a sibling tree on this box puts another one on the path), its portions win and
`tests.impact_plugin` resolves against a `tests` that has no such module. Fix: the conftest pins an
explicit `tests` module carrying its own `__path__` (commit `fade32ce`). The suite runs again — the
first thing this change made possible was the full run recorded above.

A broken test entry point is worse than a painted window: it silently removes every assertion this repo
has, and the next person concludes the code is fine because nothing fails.

## Final verification: the whole backend suite, in batches, 11/11 green

A single `pytest tests/` run kept dying at 83 % with no summary (the process disappears, exit 1, no
FAILED line) — an environment problem worth its own hunt, and not one that should hide the result. So the
same suite was run as 11 batches of ~35 files with `-p no:cacheprovider`, each with its own exit code:

| batch | files | rc | result |
|---|---|---|---|
| 1 | 35 | 0 | 338 passed |
| 2 | 35 | 0 | 275 passed |
| 3 | 35 | 0 | 316 passed |
| 4 | 35 | 0 | 295 passed, 2 skipped |
| 5 | 35 | 0 | 318 passed |
| 6 | 35 | 0 | 372 passed, 1 skipped |
| 7 | 35 | 0 | 293 passed |
| 8 | 35 | 0 | 194 passed |
| 9 | 35 | 0 | 357 passed |
| 10 | 35 | 0 | 167 passed |
| 11 | 20 | 0 | 174 passed |

**3 099 passed, 0 failed, 3 skipped.** Every spawn in `backend/` now carries the hidden flags and lives in
a kill-on-close job, and that is the suite it is green against.
