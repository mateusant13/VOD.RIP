# TC-2026-11-07 — the powershell tray popup (owner complaint, second of the day)

DM `dm-e7a108a3b0a3c88488fe`. Owner verbatim: "to vendo terminal dar pop up, DE NOVO, na minha
tela" and "essa frequencia do terminal, mesmo se fosse background, ta retardada".

## 1. The measured row (before)

`python -m watcher pops --minutes 60`:

```
3x powershell.exe   every 2791.6s (min 0.0s, 0.1/min)  fg=1/3  life=2.34-4.75s
11:53:36  term  2.34s  powershell.exe  WindowsForms10.Window.20808.app.0.3d4d28d_r9_ad1
11:53:36  term  2.34s  powershell.exe  SysShadow
          cmd: powershell.exe -STA -NoProfile -ExecutionPolicy Bypass -File tools\tray.ps1
```

`python -m watcher profile 41064`: **0.2 % of one core** — this was never a CPU problem. It is a
*visibility* problem, and the DM's own words are right that frequency is part of it: a window every
~46 minutes, in the foreground once.

## 2. What actually launched it

```
powershell.exe(41064)  <- pythonw.exe(41000)  <- ?(20060)
cmdline: pythonw.exe tools\sem-janela.py --out state\tray-boot.log -- powershell.exe -STA ... -File tools\tray.ps1
process age at the time of the DM: 29 142 s  (~8.1 h)
```

**Neither `tools/sem-janela.py` nor `tools/tray.ps1` exists in this tree any more**, and `grep -rn
sem-janela` over `backend/ scripts/ tools/` returns nothing: the feature was deleted, the process was
not. It kept relaunching a script from its own dead copy every ~46 min, and each relaunch is a
console host (powershell.exe is PE subsystem 3) plus a WinForms owner window.

That is the durable lesson: a spawn site you deleted cannot be audited, and a process you forgot
cannot be stopped by reading today's source. The tray in the current code is `pystray` **in-process**
(`backend/services/tray_service.py`), which allocates no console at all.

`taskkill /PID 41000 /T /F` returned 128 (not-found through the shim); `psutil.Process.kill()` on
41000 and 41064 ended both. Nothing respawned: there is no launcher left in the tree.

## 3. The full audit (the class, not the image)

Every spawn in the three languages, with the fix that now owns it. `hidden` means the child carries
`CREATE_NO_WINDOW` + `STARTF_USESHOWWINDOW`/`SW_HIDE` (Python backend), `windowsHide: true` (Node), or
a `wscript.exe` GUI host (`Run ..., 0, False`) for PowerShell.

| surface | sites | before | after |
|---|---|---|---|
| `backend/**/*.py` | 77 spawn sites / 38 files | 53 unsuppressed; 2 used `os.system("taskkill …")` (cmd /c — *cannot* carry the flag) | all via `services/hidden_spawn.py`; 0 raw `subprocess` spawns, 0 `os.system` |
| `scripts/`, `tools/` Python | 15 | raw `subprocess` | `scripts/lib/hidden_exec.py` |
| `scripts/`, `tools/` Node | 16 | `windowsHide` defaulted false | `scripts/lib/hidden-exec.mjs` (no string-command helper at all: `exec` goes through `cmd.exe`) |
| `scripts/` PowerShell | 32 | `Start-Process` / bare `& powershell` | `scripts/lib/HiddenProcess.ps1` (`CreateNoWindow`, correct argv quoting) |
| `tools/*.ps1` launched by a windowless host | 3 | `-WindowStyle Hidden` (applied AFTER the console exists) | `wscript.exe //B //Nologo <launcher.vbs>` — measured 2 windows -> 0 |
| scheduler / timer cadence | 1 per 20 s | `netstat` re-probed, uncached | kept uncached on purpose (that pid IS the restart detector), now hidden |

Negative control that keeps this honest: the two remaining `powershell` call sites in the backend
(`os_services._run_text`, `server_lifecycle`) and the ones in `scripts/` (`verify_gate`, `dev-all`)
were each read and are **inside** a hidden wrapper or an in-process `&` call — the audit found exactly
one real offender left, `scripts/observability/tests/test_laws.py:216 subprocess.run(["tasklist", …])`,
now routed through `hidden_exec`.

## 4. New permanent gates

| file | what it refuses |
|---|---|
| `backend/tests/test_hidden_spawn.py` | any raw `subprocess` spawn anywhere in `backend/` (absolute — no exemption, not even a call that passes `creationflags`), any `os.system` |
| `tests/test_no_console_children.py` | the same for `scripts/` + `tools/` Python, any `powershell -File` spawn from `.py`/`.mjs`, and a negative control proving the scan fires |

## 5. After

`python -m watcher pops --minutes 60`, 60 minutes later, same command on the same box:

```
TERMINALS last 60 min: 144 window(s), 15 culprit signature(s)
   90x explorer.exe       (the shell itself)
   12x chrome.exe, 6x pythonw.exe (BrandOps), 5x dwm.exe, 5x sharex.exe,
    4x brave.exe, 4x whatsapp.root.exe, 3x python.exe (BrandOps)
```

**`powershell.exe` is gone from the list.** The 3-per-hour row that produced the owner's complaint
has no successor, and no new row from this tree appeared in the window.

## 6. Ceiling declared (owner rule: optimize, never stop)

Nothing in this change stops work; the archive pass now runs under `_OWN_WRITE_CEILING_MBPS = 4.0` of
its own writeback (measured 381 MB/s -> 4.74 MB/s effective), the tray is in-process, and no timer in
this tree starts a console program.

## 7. Honest gaps

* `explorer.exe` (90 pops/hour) and `chrome.exe` are not this tree's and are not fixed here.
* The full backend suite run during this work showed 1 failure at 60 % and then the log was truncated
  by the job wrapper; a clean serial rerun is in flight and its verdict belongs in this receipt before
  it is called done.
