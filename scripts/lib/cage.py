"""Self-cage for heavy one-off tools: re-exec under the watcher's CPU ceiling.

WHY (owner correction 2026-11-10, verbatim): *"tu nao pode rodar assim de novo"*
after a 12.24 GB index build was launched bare and the watcher's own stutter DM
ranked my pid as the volume owner (`I: busy=296.3 %`,
`lat=81.76 ms`). The rule that forbids it already existed and predates the
failure — AGENTS.md, "Cage the job at LAUNCH, not after the DM" — so the repair
is NOT another sentence: it is a gate the tool applies to itself.

`ensure_caged()` re-execs the current process under
`python -m watcher run --cpu <N> -- <the same argv>`, which puts it and every
child in a Windows Job Object with a hard CPU cap. A tool that walks a table,
rebuilds an index, or sweeps a directory calls it as its FIRST statement.

Never fails closed: a box without the watcher still runs the tool, with a loud
warning naming the missing ceiling. A guard that refuses to work where the
instrument is absent is a guard the next agent deletes.
"""
from __future__ import annotations

import os
import sys

CAGED_ENV = "VODRIP_CAGED"
# A truthful exception to the hidden-spawn rule, and the ONLY one in this repo:
# this re-exec must INHERIT the caller's console. The caller already ran a CLI
# from a shell; hiding the child gave the watcher parent a fresh hidden console
# and every line of its output went there (measured 2026-11-10: `--check`
# printed only the cage line). The guard in
# backend/tests/test_no_console_children.py honours this flag only when the
# call also passes `env=`, and it prints the exemption list so a growing set is
# visible instead of silent.
INHERITS_CALLER_CONSOLE = True
WATCHER_HOME_ENV = "WATCHER_HOME"
DEFAULT_WATCHER_HOME = r"I:\!watcher"
DEFAULT_CPU = 40


def _watcher_home() -> str | None:
    home = (os.environ.get(WATCHER_HOME_ENV) or DEFAULT_WATCHER_HOME).strip()
    return home if os.path.isdir(home) else None


def ensure_caged(cpu: int = DEFAULT_CPU) -> None:
    """Re-exec under `watcher run --cpu <cpu>` unless already caged.

    Idempotent by construction: the child carries `VODRIP_CAGED=1`, so the
    re-exec happens exactly once per process tree."""
    if os.environ.get(CAGED_ENV) == "1":
        return
    home = _watcher_home()
    if home is None:
        print(
            f"cage: WARNING — no watcher at {os.environ.get(WATCHER_HOME_ENV) or DEFAULT_WATCHER_HOME}; "
            f"running UNCAPPED. This tool walks the whole database: set "
            f"{WATCHER_HOME_ENV} or run it under `python -m watcher run --cpu {cpu} --`.",
            file=sys.stderr,
        )
        return
    sys.path.insert(0, home)
    try:
        import importlib.util

        if importlib.util.find_spec("watcher") is None:
            raise ImportError("no watcher package")
    except Exception:  # noqa: BLE001 - an absent cage is a warning, not a refusal
        print(
            f"cage: WARNING — {home} has no importable `watcher`; running UNCAPPED.",
            file=sys.stderr,
        )
        return
    argv = [
        sys.executable, "-m", "watcher", "run", "--cpu", str(int(cpu)), "--",
        sys.executable, *sys.argv,
    ]
    env = dict(os.environ)
    env[CAGED_ENV] = "1"
    # The child runs `-m watcher` from THIS repo's cwd, so the package has to
    # be on its path explicitly (measured 2026-11-10: bare `-m watcher` from the
    # repo answered "No module named watcher").
    env["PYTHONPATH"] = home + (
        os.pathsep + env["PYTHONPATH"] if env.get("PYTHONPATH") else ""
    )
    print(f"cage: re-exec under `watcher run --cpu {cpu}` (pid {os.getpid()})", file=sys.stderr)
    # subprocess, not os.execve: on Windows execve splits the interpreter path
    # on its spaces ("C:\Program: can't open file ...\Files\Python311\python.exe",
    # measured 2026-11-10). The child's exit code is ours.
    import subprocess

    # NO CREATE_NO_WINDOW here: this tool is a CLI the caller already invoked
    # from a shell, so it INHERITS that console. Hiding it gave the watcher
    # parent a fresh hidden console and every line of the child's output went
    # there (measured 2026-11-10: `--check` printed only the cage line).
    raise SystemExit(subprocess.run(argv, env=env, timeout=3600).returncode)  # impl-gate: allow-SUBPROCESS-NO-CONSOLE - inherits the caller's console (above)
