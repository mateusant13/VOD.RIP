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

## Class fix in flight

An AST sweep of `backend/**/*.py` (tests excluded) lists **53** subprocess call sites without
`creationflags`. Suite 3 (`HiddenSpawnClassFix`) is migrating them onto one
`backend/services/hidden_spawn.py` with a permanent test; exempted sites must be named with a
reason, never silently skipped.

## Commits

- `75613026` — nvidia-smi children cannot paint a window, and probe every 30 s not 5
- `96f3c55c` — nvidia-smi probe gets a TTL too; panns import guarded
- `e998f070` — resource_governor: the nvidia-smi probe cannot paint a window, reads every 30 s
