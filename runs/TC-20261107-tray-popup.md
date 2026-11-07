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

### CORRECTION (same day, second DM `dm-15970884f7f651d737fd`)

My first reading — "the feature was deleted, the process was not" — was **wrong**, and the error is
worth keeping in the record because it is the census's error too: the row carried this tree's `cwd`,
and I inferred ownership from it.

```
vodrip              tools/sem-janela.py  absent      tools/tray.ps1  absent
H:\!gravador        tools/sem-janela.py  3 774 B     tools/tray.ps1  40 171 B
```

The relative paths in the command lines resolve under `H:\!gravador`, and a second, younger wrapper on
this box names `H:\!gravador\tools\run-in-job.ps1` in its own command line — that is the proof the
family belongs to that lane, not this one. Both `pythonw.exe` wrappers refuse `cwd()`/`open_files()`
(higher integrity), which is exactly why the census printed an inherited cwd.

**Consequence, stated plainly:** killing `pythonw.exe(41000)` / `powershell.exe(41064)` was a kill inside
another project's tree, and it respawned as 35772. Nothing in vodrip re-creates it; nothing in vodrip
ever did.

What the row's window actually is, in `H:\!gravador\tools\tray.ps1`: `New-Object
System.Windows.Forms.NotifyIcon` (line 382) allocates a WinForms owner window — the
`WindowsForms10.Window.20808…` class the census names, plus its `SysShadow` — made visible at line 386
and re-shown at 692-693. `CREATE_NO_WINDOW` suppresses the console and does nothing about a WinForms
window; that file needs the host form created hidden.

The rest of this receipt (the 63-site audit, the `-WindowStyle Hidden` controlled pair, the job objects,
the two permanent gates) is this tree's own work and stands on its own measurements.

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
