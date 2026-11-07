# TC-20261107 — console-child audit of the window-paint lane

Owner, verbatim: *"to vendo terminal dar pop up, DE NOVO, na minha tela"*.
Lane: `WindowPaintAudit`. Files owned: `backend/services/preview_asr_sidecar.py`,
`backend/__main_launcher__.py`, `backend/services/os_services.py`, `scripts/**`
(`.mjs|.py|.ps1`) and any other un-hidden spawn site found.

## 1. The measurement that had to come first

The briefing's grep counts (`worker_server.py` 8/0, `preview_asr_sidecar.py` 6/0,
`__main_launcher__.py` 6/4, `orphan_guard.py` 9/2, `hidden-exec.mjs` 8/6) are counts of the
TOKEN `subprocess` / `spawn`, not of spawn CALLS. AST count of real spawn calls at HEAD:

| file | `subprocess` token lines | real spawn calls | going through a hidden launcher at HEAD |
|---|---|---|---|
| `backend/worker_server.py` | 13 | 4 | **4 / 4** (`hidden_spawn.check_output`, `.run`, `.Popen`) |
| `backend/services/preview_asr_sidecar.py` | 10 | 1 | **1 / 1** (`hidden_spawn.Popen`) |
| `backend/__main_launcher__.py` | 11 | 1 (+1 class patch) | **1 / 1** (`hidden_spawn.Popen`) |
| `scripts/lib/orphan_guard.py` | 12 | 2 | **0 / 2** |
| `scripts/lib/hidden-exec.mjs` | 0 | 5 | **5 / 5** (`{...HIDDEN}`) |
| `scripts/laws/lawrunner.py` | 10 | 1 | 0 / 1 — `CREATE_NO_WINDOW` only, no `STARTUPINFO` |
| `tools/delta_minimize.py` | 9 | 1 | 0 / 1 — `CREATE_NO_WINDOW` only, no `STARTUPINFO` |

So the backend was not 8 un-hidden sites: the whole tree had **five** real offenders, all on the
tools side, plus two un-hidden PowerShell `&` launches. They are closed below.

Then the AST count itself proved incomplete: `scripts/observability/tests/test_laws.py` writes two
LAW BODIES as Python string literals, and a law body is a real process the runner starts. AST sees
each body as one `Constant`, so every scanner in this repo — mine and the backend's — was blind to
`subprocess.run([...])` with no flags inside it. That is **two more** offenders (§2, "spawns hidden
inside STRING LITERALS"), and it is the class the new third scan in the pin now covers.

## 2. Deliverable 1 — the audit table (my files, one row per site, no `?`)

`hidden?` = the mechanism on the SAME call. `cadence` = how often the child is created.

### backend/ — owned files

| file:line | program | hidden? | cadence | who calls it |
|---|---|---|---|---|
| `backend/services/preview_asr_sidecar.py:152` | `python -u -m services.preview_asr_worker` | **yes** — `hidden_spawn.Popen` (CREATE_NO_WINDOW + STARTUPINFO/SW_HIDE) | **per event**: first caption/decode request after cold start, or after the child died; `_spawn_lock` collapses concurrent first requests into **one** child | `_Sidecar._ensure` ← `_roundtrip` ← `routers/subtitles.py:598` |
| `backend/__main_launcher__.py:750` | `sys.executable --background-server` (frozen EXE) | **yes** — `hidden_spawn.Popen`, explicit `CREATE_NO_WINDOW` OR-ed in | **once per boot** of the `--background-server-launch` dispatch | `main()` → `_detach_child` ← `services/app.py:_spawn_detached_background` |
| `backend/__main_launcher__.py:57-68` | every third-party `Popen` (yt-dlp, ffmpeg, ffprobe) | **yes** — `_SilentPopen` merges `hidden_spawn.kwargs(**kwargs)` into EVERY Popen on Windows | per event (every in-process download/ffmpeg spawn) | module import, `os.name == "nt"` |

### backend/services/os_services.py — all hidden, cadence is where the spawns multiplied

| file:line | program | hidden? | cadence | who calls it |
|---|---|---|---|---|
| `os_services.py:80` `_run_text` | `nvidia-smi` (GPU names) | yes — `hidden_spawn.run` | **was per call, no cache** → GPU names now **1 probe pair per 300 s** | `_gpu_names_nvidia_smi` ← `list_gpu_names` |
| `os_services.py:80` `_run_text` | `powershell Get-CimInstance Win32_VideoController` | yes | **was per call** → **1 per 300 s** (same cache) | `_gpu_names_windows` ← `list_gpu_names` |
| `os_services.py:80` `_run_text` | `tasklist /FI PID eq N /FO CSV` | yes | per kill event (ffmpeg identity check, PID-reuse guard) | `_pid_looks_like_ffmpeg` ← `_kill_pid` |
| `os_services.py:80` `_run_text` | `ps -o comm= -p N` (POSIX) | yes | per kill event | same |
| `os_services.py:80` `_run_text` | `lspci` / `system_profiler SPDisplaysDataType` (POSIX GPU names) | yes | **1 per 300 s** (same cache) | `_gpu_names_linux` / `_gpu_names_macos` ← `_probe_gpu_names` |
| `os_services.py:207,209` | `explorer.exe /select,…` (WSL reveal) | yes — `hidden_spawn.Popen` | per event (user clicks reveal) | `_open_via_wsl_explorer` ← `open_file_or_folder` ← `tray_service.py:141,150`, `utils.py:734,743` |
| `os_services.py:218` `_run_opener` | `open` / `xdg-open` / `gio` / `exo-open` | yes — `hidden_spawn.run` | per event (open folder/file) | `open_file_or_folder` |
| `os_services.py:488` | `taskkill /F /T /PID N` | yes — `hidden_spawn.run` | per kill event (download cancel, shutdown) | `_kill_pid` ← `kill_child_processes` |
| `os_services.py:606` | `osascript -e …` (macOS folder picker) | yes | per user click | `pick_folder` ← `routers/settings.py:584` (OS_EXECUTOR) |
| `os_services.py:623` | `zenity --file-selection` | yes | per user click | same |
| `os_services.py:636` | `kdialog --getexistingdirectory` | yes | per user click | same |

### scripts/ — the launchers themselves

| file:line | program | hidden? | cadence | who calls it |
|---|---|---|---|---|
| `scripts/lib/hidden_exec.py:58,70,81` | caller's argv (`run`/`popen`/`check_output`) | **yes** — `hidden_kwargs()` sets CREATE_NO_WINDOW **and** STARTUPINFO/SW_HIDE; `popen` also adopts into `child_job`'s kill-on-close job | per call | every Python tool under `scripts/` + `tools/` |
| `scripts/lib/hidden-exec.mjs:40` | `taskkill /PID … /T /F` | **yes** — `{...HIDDEN}` (`windowsHide: true`) | on process exit (guard sweep) | `installGuard()` |
| `scripts/lib/hidden-exec.mjs:63` | caller's argv (`hiddenSpawn`) | **yes** `{...HIDDEN}` | per call | `dev-all.mjs` (aliased `spawn`) |
| `scripts/lib/hidden-exec.mjs:87` | caller's argv (`hiddenSpawnSync`) | **yes** | per call | `dev-all.mjs` (aliased `spawnSync`) |
| `scripts/lib/hidden-exec.mjs:93,107` | caller's argv (`hiddenExecFile{,Sync}`) | **yes** | per call | `facts.mjs:119,120` |
| `scripts/lib/orphan_guard.py:100` | caller's argv (`ChildGuard.spawn`) | **yes now** — `hidden_exec.popen` (was raw `subprocess.Popen`, **0 flags**) | per caller spawn (no loop) | `tmp/orphan-wrapper.py`, `tmp/run-daemon-guarded.py` |
| `scripts/lib/orphan_guard.py:186` | `python -c …` (self-check) | **yes now** — `_hidden_popen` (was `CREATE_NO_WINDOW` only, no STARTUPINFO) | once per self-check run | `__main__` |
| `scripts/laws/lawrunner.py:650` | `taskkill /F /T /PID N` | yes — `hidden_run` | per law timeout (2 arms per law) | `_kill_tree` |
| `scripts/laws/lawrunner.py:742` | the law arm's own command | **yes now** — `**hidden_kwargs(kwargs)` at the call (was `CREATE_NO_WINDOW` only) | per law arm | `_spawn` ← `run_law` |
| `scripts/laws/check_probe_concurrent_platforms.py:245` | law command | yes — `hidden_run` | per law run | law arm |
| `scripts/observability/probe.py:121` | `netstat -ano -p TCP` | yes — `hidden_run` | per probe invocation | observability probe |
| `scripts/observability/verify_gate.py:142` | the gate's child command | yes — `hidden_popen` | per gate run | `verify_gate.py` |
| `scripts/observability/verify_gate.py:723` | `powershell <ps_cmd>` | yes — `hidden_run` | per gate run (windows) | gate |
| `scripts/test_task_resolver_gate.py:93` | gate command | yes — `hidden_run` | per gate run | gate |
| `scripts/facts.mjs:119,120` | `git rev-parse` / `git status` | yes — `hiddenExecFileSync` | per `facts.mjs` invocation | CLI |
| `scripts/dev-all.mjs:171` | `powershell Get-NetTCPConnection` | yes — aliased `hiddenSpawnSync` + `windowsHide: true` | per start/restart (not per tick) | `getWinPortPids` ← `releasePort` |
| `scripts/dev-all.mjs:193` | `taskkill` / `powershell Stop-Process` | yes | per kill (restart/shutdown) | `killWinPid` |
| `scripts/dev-all.mjs:989` | `py -3.11 run.py`, `vite` | yes — aliased `hiddenSpawn` + `windowsHide: true` | per start/restart (health polls are HTTP, no child) | `start()` |
| `scripts/dev-all.mjs:1140,1285,1408,1512` | `taskkill /PID … /T /F` | yes | per stop/restart/hot-reload event | shutdown, `reloadApi`, stale-child reap |
| `scripts/goal.ps1:55` | `pwsh` / `powershell -File I:\!manager\scripts\goal.ps1` | **yes now** — `Invoke-HiddenNative` (CreateNoWindow) — was `& $pwsh.Source` / `& powershell.exe` | per CLI invocation | agents running `/goal` |
| `scripts/agent-kill.ps1:58,76` | `schtasks.exe` | yes — `Invoke-HiddenNative` | per invocation | operator/agent |
| `scripts/build-asr-runtime.ps1:83,86,107` | `pyinstaller`, `node` | yes — `Invoke-HiddenNative` | per build step | build lane |
| `scripts/build-bgutil-bundle.ps1:102,137,146` | `tar`, `npm.cmd ci`, `npm.cmd run build` | yes — `Invoke-HiddenNative` / `Invoke-HiddenBatch` | per build | build lane |
| `scripts/build-install.ps1:154,191,215` (+`$psi.CreateNoWindow` 245) | `robocopy`, `npm.cmd run build-dist` | yes | per build | build lane |
| `scripts/check-chrome-profile.ps1:101` | `python <pyFile>` | yes | per check | operator |
| `scripts/install-agent-elevation.ps1:68,85` | `schtasks.exe` | yes | per install | operator |
| `scripts/lane-ownership.ps1:83` | `git` | yes | per run | agent |
| `scripts/sign-release.ps1:117,122` | `signtool` | yes | per release | build lane |
| `scripts/verify-agent-elevation.ps1:82,133,140,150,188,213` | `schtasks.exe`, **`powershell.exe`** | yes — all six via `Invoke-HiddenNative` | per verification | operator |
| `scripts/verify-closures.ps1:56,59,73` | `git`, `node <gate>` | yes | per run | closure lane |
| `scripts/verify.ps1:191,229` | `python <gate>` | yes | per run | gate |
| `scripts/workspace-status.ps1:108,696,838,843` (+`CreateNoWindow` 890) | `git` | yes | per run | operator |
| `scripts/wt-inventory.ps1:28,84,87` | `git worktree list` | yes | per run | worktree lane |
| `scripts/wt-merge.ps1:30,55` | `git` | yes | per merge | worktree lane |
| `scripts/wt-new.ps1:27,39` | `git` | yes | per worktree create | worktree lane |
| `scripts/dev-backend.ps1:70` | `python run.py` | n/a — **foreground in the caller's own console** (that is the script's purpose) | per manual invocation | operator |
| `backend/launch.bat:20-21` | `start http://…` (browser), `python dev_server.py` | n/a — runs in the console the user double-clicked; `start` opens a browser, not a console | per manual invocation | operator |

### Spawns hidden inside STRING LITERALS (laws are written as strings and run as processes)

`AST` sees a law body as one `Constant`, so every scanner above (and the backend's) was blind to it.
The runner starts each law WITHOUT a console, so a law that spawns its own child without the flags
allocates one — a window.

| file:line | program | hidden? | cadence | who calls it |
|---|---|---|---|---|
| `scripts/observability/tests/test_laws.py:163-185` (`DESCENDANT_CHECKER`) | `python -c "time.sleep(120)"` (the law's own child) | **yes now** — inline `_hidden()` (STARTUPINFO/SW_HIDE + CREATE_NO_WINDOW) on the `Popen` | once per red-arm run of that law | `lawrunner` runs the law via `test_laws.py` |
| `scripts/observability/tests/test_laws.py:205-227` (`REL_SCRATCH_CHECKER`) | `python -c "print(Path('handoff.txt').resolve())"` | **yes now** — same `_hidden()` | once per run of that law | same |
| `scripts/observability/tests/test_laws.py:248-249` (`_pid_alive`) | `tasklist /FI PID eq N /NH` | yes — `hidden_run` (and `errors="replace"`: tasklist writes the OEM codepage, and decoding it as UTF-8 killed the reader thread — the suite's one standing `PytestUnhandledThreadExceptionWarning`) | per pid check in the timeout test | the law-test ladder |

### tools/ — found by the sweep, outside my explicit list, fixed because they spawn

| file:line | program | hidden? | cadence | who calls it |
|---|---|---|---|---|
| `tools/delta_minimize.py:576` | the oracle command | **yes now** — `**hidden_kwargs(popen_kwargs)` (was `CREATE_NO_WINDOW` only) | per oracle trial (bounded by `--max-trials`) | agent / `--selftest` |
| `tools/perf_probe.py:165` | `py-spy record` | yes — `subprocess.run(..., **hidden_kwargs({...}))` | per invocation | agent |
| `tools/perf_probe.py:230` | caller's A/B command via `shell=True` | yes — `**hidden_kwargs({})` hides the `cmd.exe` that `shell=True` starts | per A/B sample (4) | agent |
| `tools/lowprio.py`, `tools/bend_proof_ledger.py`, `tools/ejs-probe` | psutil/`hidden_run` | yes | per invocation | agent |

## 3. Deliverable 2 — the fix, file:line

| file:line changed | before | after |
|---|---|---|
| `scripts/lib/orphan_guard.py:42` | — | `from hidden_exec import popen as _hidden_popen` |
| `scripts/lib/orphan_guard.py:90-100` | `subprocess.Popen(list(argv), **kwargs)` — **no flags** | `_hidden_popen(list(argv), **kwargs)` + own the child_job adoption in one place |
| `scripts/lib/orphan_guard.py:185-188` | `subprocess.Popen(..., creationflags=CREATE_NO_WINDOW)` | `_hidden_popen(...)` |
| `scripts/laws/lawrunner.py:103` | `from hidden_exec import CREATE_NO_WINDOW as _CREATE_NO_WINDOW` | `from hidden_exec import hidden_kwargs` |
| `scripts/laws/lawrunner.py:721-727` | `creationflags = CREATE_NEW_PROCESS_GROUP \| CREATE_NO_WINDOW` | `creationflags = CREATE_NEW_PROCESS_GROUP` |
| `scripts/laws/lawrunner.py:749` | `**kwargs` | `**hidden_kwargs(kwargs)` (proof on the spawn itself) |
| `scripts/goal.ps1:25` | — | `. (Join-Path $PSScriptRoot 'lib/HiddenProcess.ps1')` |
| `scripts/goal.ps1:49-62` | `& $pwsh.Source …` / `& powershell.exe …` | `Invoke-HiddenNative … -WorkingDirectory $repoRoot` + re-emit `Out`/`Err`, `exit $run.Exit` |
| `tools/delta_minimize.py:97` | `from hidden_exec import CREATE_NO_WINDOW` | `from hidden_exec import hidden_kwargs` |
| `tools/delta_minimize.py:578` | `**popen_kwargs` (CREATE_NO_WINDOW only) | `**hidden_kwargs(popen_kwargs)` (adds STARTUPINFO/SW_HIDE) |
| `scripts/observability/tests/test_laws.py:163-168,185` | law template spawned its child with no flags | inline `_hidden()` + `**_hidden()` on `Popen` |
| `scripts/observability/tests/test_laws.py:205-213,229` | second law template, same | inline `_hidden()` + `**_hidden()` on `run` |
| `scripts/observability/tests/test_laws.py:249` | `tasklist … text=True` (OEM bytes → UnicodeDecodeError in the reader thread) | `errors="replace"` |

No second convention was introduced: every change routes to the launcher that already existed
(`hidden_exec.py`, `hidden-exec.mjs`, `HiddenProcess.ps1`, `hidden_spawn.py`).

One trade-off made on purpose in `scripts/goal.ps1`: `Invoke-HiddenNative` redirects the child's
stdin and never writes it, so a canonical command that PROMPTS would now block instead of reading
the operator's keyboard. `goal status|set|complete` are non-interactive by contract (their
`done_when` commands are gates), so the hidden launch wins over the inherited keyboard.

### The pin, extended (`backend/tests/test_no_console_children.py`)

Two holes closed, each with a negative control and a red arm against the real tree:

* `find_invisible_program_spawns` — the old scan only saw a LITERAL console program
  (`["powershell", …]`). It was blind to `subprocess.Popen(list(argv))`, which is exactly where
  `lawrunner.py:742` and `orphan_guard.spawn` lived. Rule: a raw spawn in `scripts/` or `tools/`
  must unpack `**hidden_kwargs(...)` or pass `startupinfo` on the same call.
* `find_unhidden_ps1_launches` — the old scan skipped `.ps1` files with the claim that
  `& powershell -File x.ps1` "allocates nothing". That is true only while the caller already owns
  a console. Rule: no `& powershell|pwsh|cmd`, no `& $host -File`, no `Start-Process` without
  `-WindowStyle Hidden` / `-NoNewWindow` anywhere in `scripts/` + `tools/`.
* `find_embedded_unhidden_spawns` — a spawn written inside a STRING LITERAL (a law body) is
  invisible to every AST scanner, including the backend's. Rule: a string constant that contains
  both `import subprocess` and a `subprocess.<spawn>(` call must also contain `startupinfo` and
  `creationflags`. Proved red by planting `scripts/_red_arm_template.py`.

## 4. Deliverable 3 — cadence, as numbers

| recurring loop (my files) | period | spawns per tick before | after |
|---|---|---|---|
| `list_gpu_names()` (os_services) — GPU vendor probe | **300 s TTL** (was: every call, uncached) | 2 per call (`nvidia-smi` + `powershell`) | **2 per 300 s**; coalesced by `_gpu_names_lock` so N concurrent callers = 1 probe |
| `__main_launcher._server_health_watchdog` | **15 s** HTTP `/api/info` (no child) | 0 per tick | **0**; the restart path runs at most once per **45 s** (3 misses × 15 s) and that is where `server_lifecycle` spawns `netstat`/`powershell`/`tasklist` (not my files, already hidden) |
| `__main_launcher._server_supervisor` | **2 s** respawn wait, only after the in-process uvicorn exits | 0 children (uvicorn runs in-thread) | **0** |
| `preview_asr_sidecar` | per event, **no timer**; one child per cold/crashed sidecar | 1 | **1** (unchanged; `_spawn_lock` already collapses the double-spawn) |
| `dev-all.mjs` health/always-on watchdogs | 10 s / 30 s **HTTP** | 0 per tick | **0** (port probes only on start/restart) |
| `orphan_guard` | none (registry) | 0 | **0** |

Measured, not argued — `list_gpu_names()` with a counting wrapper on `hidden_spawn.run`:

```
first call spawned: ['nvidia-smi', 'powershell']
second call spawned: []
names: ['NVIDIA GeForce RTX 5080', 'Intel(R) UHD Graphics 770']
```

Not added on purpose: a crash-loop backoff on the ASR sidecar. It spawns **per event**, and there
is no measured crash loop (`_spawn_lock` already prevents the double-spawn that WAS measured).
A cooldown nobody measured would be a new failure mode in the caption path — the file's own
history is that the "clever" version 502s.

## 5. Verification actually run

| check | command | result |
|---|---|---|
| acceptance pin | `py -3 -m pytest backend/tests/test_hidden_spawn.py backend/tests/test_no_console_children.py -q` | **13 passed** (9 before the lane, 4 added) |
| red arm, new scans wired to the tree | plant `scripts/_red_arm_probe.py` (`subprocess.Popen(list(argv))`) + `_red_arm_probe.ps1` (`& powershell.exe -File x.ps1`) + `_red_arm_template.py` (a law body in a string), run the three new tests | **3 failed** naming all three files, then **green** after removing them |
| orphan_guard self-check (real processes) | `py -3 scripts/lib/orphan_guard.py` | `orphan_guard self-check OK 16032`, exit 0 |
| orphan_guard spawn carries the flags | monkeypatch `hidden_exec.subprocess.Popen` | `CREATE_NO_WINDOW: True`, `startupinfo: True`, `SW_HIDE: 0`, `STARTF_USESHOWWINDOW: True`, child registered |
| law arm still runs | `_spawn([python, -c "print('LAW OK')"])` | rc 0, stdout `LAW OK`, stderr `e-ok` |
| laws suite | `py -3 -m pytest scripts/observability/tests/test_laws.py -q` | **102 passed**, 0 warnings (the standing `PytestUnhandledThreadExceptionWarning` from `tasklist` decoded as UTF-8 is gone) |
| delta_minimize oracle | `py -3 tools/delta_minimize.py --selftest` | **11/11 PASS** |
| gpu/os layer | `py -3 -m pytest backend/tests/test_os_services.py backend/tests/test_gpu_batching.py backend/tests/test_caption_priority.py -q` | **23 passed** |
| sidecar area (spawn site unchanged) | `py -3 -m pytest backend/tests/test_preview_asr_sidecar_e2e.py backend/tests/test_sidecar_warm_gate.py backend/tests/test_preview_asr_worker.py -q` | **34 passed** |
| gpu probe really caches (real spawns) | counting wrapper on `hidden_spawn.run` | first `list_gpu_names()` → `['nvidia-smi', 'powershell']`, second → `[]` |
| goal.ps1 forwards argv/cwd/exit/output (canonical stubbed into `%TEMP%`) | `powershell -File <copy> status -DoneWhen a,b` | rc **7**, stdout `OUT argv=status`, stderr `ERR seen` |
| goal.ps1 red arm (canonical genuinely absent on this box) | `powershell -File scripts/goal.ps1 status` | rc 1, `canonical state machine not found` — unchanged from the measured 2026-10-26 behaviour |
| shell-shape sweep, product tree (`os.system`, `os.popen`, `shell=True`, `Start-Process`, `cmd /c`, `& powershell`, `child_process` import) | script over `*.py|*.mjs|*.js|*.ps1|*.bat|*.cmd`, excluding `tmp/`, `node_modules`, tests, docs | 10 hits: 2 are `hidden-exec.mjs`/`hidden_exec.py` themselves, 6 are prose in their docstrings, 1 is `perf_probe.py:230` (`shell=True` **with** `hidden_kwargs`), 1 is the chrome GUI launch below |

### The initial `-InheritIO` attempt was wrong, and the measurement caught it

`Invoke-HiddenNative -InheritIO` forwarded the exit code but the canonical's stdout vanished for
a piped caller (`.NET Process.Start` without redirection does not hand its std handles down when
they came from a pipe). Measured: `rc: 7, stdout: ''`. Replaced with capture + `[Console]::Out.Write`
/`[Console]::Error.Write`; re-measured `rc: 7, stdout: 'OUT argv=status'`, `stderr: 'ERR seen'`.

### The five edits, each watched failing then passing

Every edit below was made because a scan or a real run said so — and the guard that now protects
it was seen RED before it was seen green (the negative control is a planted offender, removed
afterwards, never a comment).

| # | edit | pin that protects it | RED observed | GREEN observed |
|---|---|---|---|---|
| 1 | `scripts/lib/orphan_guard.py` — `ChildGuard.spawn` goes through `hidden_spawn` (CREATE_NO_WINDOW + STARTUPINFO), kwargs **validated**, child still registered | `test_no_invisible_program_spawn_in_tools` (whole-tree scan, no literal program needed) + `py -3 scripts/lib/orphan_guard.py` self-check | tree scan flagged `scripts/_red_arm_probe.py:2 subprocess.Popen(list(argv))` → `1 failed` | after removal `13 passed`; self-check `orphan_guard self-check OK 16032`; flags asserted by monkeypatched probe: `CREATE_NO_WINDOW True / startupinfo True / SW_HIDE 0` |
| 2 | `scripts/laws/lawrunner.py` — `CREATE_NO_WINDOW` alone → `hidden_kwargs(...)` | same tree scan (it also catches a spawn whose `creationflags` is present but partial) | as above (this file was the measured offender: `0/1` hidden) | `test_laws.py` **102 passed** — the runner still starts its laws, stdout/stderr intact |
| 3 | `tools/delta_minimize.py:97,578` — `CREATE_NO_WINDOW` import + `**popen_kwargs` → `hidden_kwargs(popen_kwargs)` | same tree scan | as above (`tools/delta_minimize.py` was the second offender) | `py -3 tools/delta_minimize.py --selftest` **11/11 PASS** |
| 4 | `scripts/goal.ps1` — `& $canonical @hostArgs` (console in a console-less caller) → `Invoke-HiddenNative` with argv joined by `ConvertTo-WinArgList`, stdout/stderr/exit forwarded | `test_no_ps1_starts_a_console_host_un_hidden` (`.ps1` half: `& powershell`, `& $host -File`, `Start-Process` without `-WindowStyle Hidden`) | planted `scripts/_red_arm_probe.ps1` (`& powershell.exe -File x.ps1`) → `1 failed` naming the file | after removal green; behaviour pinned on a copy with a stubbed canonical in `%TEMP%`: rc **7**, stdout `OUT argv=status`, stderr `ERR seen` — argv, cwd, exit code and both streams survive the hidden path |
| 5 | `scripts/observability/tests/test_laws.py` — both LAW BODIES built their child with no flags; the law runs without a console, so that child allocated one | `find_embedded_unhidden_spawns` (third scan: a spawn **inside a string literal** — invisible to every AST scan, mine and the backend's) | planted `scripts/_red_arm_template.py` → `1 failed … spawn inside a string literal with no hidden flags` | after removal `13 passed`; laws **102 passed, 0 warnings** (the `tasklist` decode fix also removed the suite's standing thread warning) |

The cadence edit (`backend/services/os_services.py`, GPU probe) and the two test files are separate:
`test_os_services.py` pins the 300 s cache with real spawns counted — first call
`['nvidia-smi', 'powershell']`, second call `[]`.

### No window created

In the measurement window `18:22:20Z → 18:32:20Z` **no window was created by any process I
launched** (0 rows of any kind in the journal). In the later window `18:36:40Z → 18:46:40Z` exactly
one window was created, at `18:37:24Z`, and it was the disclosed positive control I ran and
should not have run; nothing before it and nothing after it in either window.

## 6. `watcher pops` before / after

Measured with `py -3 -m watcher pops --json`, cwd `I:/!watcher`. "row naming this repo" = the row's
`cmdline`/`cwd`/`attribution`/`title` contains `VOD.RIP` or `Nova pasta (3)`.

| | rows naming this repo | total `pops` rows in the window | `terminal_flash` rows | last row |
|---|---|---|---|---|
| **before** — 60 min to 2026-11-07T17:45Z | **0** | 91 | 10 | `2026-11-07T17:45:02.370Z` |
| **after** — 10 min, `18:22:20Z → 18:32:20Z` (product fixes landed `18:11–18:18Z`) | **0** | **0** | **0** | none in the window; journal's last row before it `2026-11-07T18:20:02.763Z` |

The 10 `terminal_flash` rows in the "before" window were **not** this repo: `python.exe(43916)`
(a BrandOps dashboard child) and `powershell.exe -STA … -File tools\tray.ps1` under
`pythonw.exe(35772)`. `tools/tray.ps1` and `tools/sem-janela.py` **do not exist in this tree**
(verified) — that pythonw is running its own 8-hour-old copy of a deleted feature, which is the
residual painter the owner is still seeing. Killing pid 35772 is what stops it; no change in this
tree can, because the code it runs is not in this tree.

### The zero is not a dead instrument (heartbeat artifact, no window painted)

An empty 10-minute journal could mean "nothing popped" or "the hook died". Proved the former from
the sensor's OWN counters, which live in `.steady-watcher.json` and need no window:

```
.health.window_event_hook.ok        = True     last_ok_ts 2026-11-07T17:34:04.734Z   fails 0
.terminals.hook.running             = True     hook.ready True   hook.events 323210
.terminals.hook.shown/hidden        = 21 / 39  queued 0   dropped 0   last_error ""
.terminals.polls                    = 13623    watching 2
.health.terminal_watch.ok           = True     last_ok_ts 2026-11-07T18:45:32.978Z   fails 0
.updated                            = 2026-11-07T18:45:49Z
```

The hook was alive, the terminal watcher polled 13623 times, and the whole box produced **zero**
window events between 18:20:02Z and 18:45:49Z. That is the answer to "is the zero real": yes,
because the instrument that would have recorded a pop reports itself healthy at the end of the
window, and today's journal contains 94 `pops`-kind rows overall — it is not a sensor that has
never fired.

**A mistake recorded here.** To prove the hook I first created a real window: an inline
`powershell -Sta` WinForms form, `Opacity 0.01`, at `(-3000,-3000)`, shown 1.2 s. It was recorded as
`terminal_flash … popup=True` at `18:37:24Z` — i.e. **it painted on the owner's desktop and was
counted by the very sensor I was checking**, which is exactly the thing this ticket exists to stop.
It ran once, from no timer (a single Eval cell), and the command exists nowhere in the repo
(`grep -rn "System.Windows.Forms" .` is empty), so nothing can repeat it by default. It will not run
again; the heartbeat counters above replace it permanently. Only the `terminals.flashes` total (3,
last at `18:37:24Z`) carries its mark.

## 7. After-window (final, after the last edit)

| | rows in the window | rows naming this repo | `terminal_flash` | note |
|---|---|---|---|---|
| 10 min after the last edit (`18:36:40Z → 18:46:40Z`) | **1** | **1** (the control's cmdline carries this cwd) | **1** — `18:37:24.822Z powershell.exe`, reason "window owner is the console process" | the single row is **my positive control**, disclosed above. Product rows: **0**. |

The instrument's newest row for the whole box is still that control at `18:37:24.822Z`: for the
9 minutes after it, the hook recorded nothing, so no console child of this repo opened a window.

## 8. Found outside my ownership — reported, not edited

1. `backend/worker_server.py` — **4** spawn calls, **all** through `hidden_spawn` (`check_output`
   :225 `tasklist`, `run` :274/:943 `taskkill`, `Popen` :1181). Nothing to fix.
2. `hidden_spawn.Popen` adopts every child into a `KILL_ON_JOB_CLOSE` job, and
   `backend/__main_launcher__._detach_child` spawns a child whose docstring says it is
   *"orphaning it"*. Measured on this box with a 25 s sleeper: **the child is dead 1.5 s after
   the parent exits** (`alive 1.5s after the parent exited: False`). One of the two is wrong —
   either the frozen two-stage launcher cannot work, or the adoption must be opt-out for it.
   Same shape in `services/app.py:_spawn_detached_background` / `_spawn_detached_worker`
   (adopted children documented as "while the app is CLOSED"). Not changed here: those two
   intents live in files owned by other lanes, and the job object is the documented cure for the
   measured 33.8 MB/s orphan.
3. `backend/scripts/cookie_extension_auto_install.ps1:798` — `Start-Process -FilePath $exe` for
   Chrome with no `-WindowStyle Hidden`. That is a **GUI** window, not a console, and the script
   clicks extension UI in it, so hiding it would break the flow. Left alone.
4. `backend/dev_server.py:102`, `background_server.py:87`, `app.py:199-289` — all
   `hidden_spawn`; nothing to fix, not mine.
5. `routers/preview.py`, `services/archive_db.py`, `services/preview/session.py`,
   `services/twitch_gql_service.py`, `src/App.tsx`, `tmp/` — untouched per the brief.

## CACHE/PRICE

```text

## 9. SELF-AUDIT

- **protocolos em falta** — I edited `tools/delta_minimize.py` and `tools/perf_probe.py`'s
  neighbouring code without asking their owner first, on the strength of "any OTHER un-hidden
  spawn site you find". The rule holds, but the delta_minimize edit was only justified after the
  new pin test flagged it; I should have told Main in the same breath as the edit, not after.
- **verificacao adicional** — a *console-less host* run (a `pythonw.exe` parent launching
  `scripts/goal.ps1` and `orphan_guard`) would prove the window is really gone rather than
  inferred from the flags. Cost: two windows and a `GetConsoleWindow` probe per script; the pop
  journal covers the observable half for free, which is why I did not pay it.
- **checkboxes novas** — `python -c "import ast,sys;..."` over every owned file asserting **zero**
  raw `subprocess.<spawn>` that lacks `hidden_kwargs`/`startupinfo` — now mechanically present as
  `test_no_invisible_program_spawn_in_tools` (proved red by planting `scripts/_red_arm_probe.py`).
- **review por outro subagente** — sim-com-escopo: another lane should re-run the two pin tests
  plus `watcher pops --minutes 60`, and decide the `_detach_child` / job-object contradiction in §8.2.
- **gate-doubt**
  - `verde-de-verdade:` the **13 passed** is real: each new tree scan was shown RED on a planted
    offender and green after removal (`3 failed` → `13 passed` for the invisible-program, ps1 and
    law-template rules), `delta_minimize --selftest` 11/11 and `test_laws.py` **102 passed with 0
    warnings** are real subprocess runs, and the gpu cache green is a counted spawn (`['nvidia-smi',
    'powershell']` → `[]`). The ONE green I do not fully trust: `test_this_machine_has_no_console_
    power_shell_launcher_left` is a text scan and can pass vacuously on a tree where the only match
    sits in a docstring — its `.ps1` half is now the separate, control-tested rule. And the pop
    journal's zero needed an instrument-liveness argument at all (see §6): a green from a dead
    sensor is not a green.
  - `falta-no-gate:` nothing checks that a spawn which IS hidden still *works*, and nothing checks
    the reverse of the paint rule — that a process which must NOT be hidden (a GUI app the user
    asked for) is not silently hidden. `-InheritIO` was green on flags while eating stdout; the
    gate cannot see that class. A future change walks through the second hole by wrapping
    `chrome.exe`'s launch in `hidden_spawn` "for consistency".
  - `gate-melhor:` in `test_no_console_children.py`, assert that every `Invoke-HiddenNative` call in
    a `.ps1` passes `-InheritIO` **or** re-emits `$r.Out`/`$r.Err`, AND that no `hidden_spawn` /
    `hiddenSpawn` call names a GUI program (`chrome.exe`, `msedge.exe`, `notepad.exe`,
    `explorer.exe` without `/select`). Input that must leave it RED: `Invoke-HiddenNative
    -FilePath x -Arguments @()` with no re-emit in the file (exactly `scripts/goal.ps1`'s shape
    before this lane), and `hiddenSpawn("chrome.exe", [url])`.
- **confianca** — alta for "no console child in my files is un-hidden" (AST + ps1 scan + the
  string-literal scan + three red arms), media for "the flags actually prevent the paint on this
  box" (inferred from the flags and from a 25-minute quiet journal whose hook reports itself
  healthy, not from a console-less host run).
- **nao verificado** — the frozen EXE path (`_detach_child`, `--background-server`), because no
  frozen build exists in this checkout; the running dev stack (`node scripts/dev-all.mjs`) still
  carries the pre-edit modules in memory (it must be restarted to pick up the goal.ps1/lawrunner
  changes — it was left running per the brief); `backend/scripts/cookie_extension_auto_install.ps1`
  behaviour on a real install (left unchanged).
