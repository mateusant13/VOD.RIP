#!/usr/bin/env pythonw
"""Run `node` with NO console window — the one launcher every node command in this repo goes through.

WHY THIS EXISTS (measured on this box, 2026-11-09, owner complaint #7 of the class):
    the painter was `node node_modules/vite/bin/vite.js build`, spawned bare from an agent's shell.
    `python -m watcher pops --minutes 60` printed the row verbatim:
        13:42:09  node.exe PseudoConsoleWindow
                  cmd: node node_modules/vite/bin/vite.js build
        13:42:12  FG  term  4.55s  windowsterminal.exe  CASCADIA_HOSTING_WINDOW_CLASS
    and the A/B on the same box: `node -e 0` through `CREATE_NO_WINDOW` produced NO row in the
    pops window, while the bare spawn produced a foreground terminal that the owner saw.

`windowsHide: true` inside a Node parent is not enough when the parent itself has no console:
Windows allocates a NEW console for the child and Windows Terminal paints it. A pythonw parent
that ORs CREATE_NO_WINDOW gives node an invisible console, and every grandchild inherits it.

USAGE
    pythonw.exe scripts/hidden-node.py scripts/verify-warm-instant.mjs --per-platform 8
    pythonw.exe scripts/hidden-node.py node_modules/vite/bin/vite.js build
    (from bash: "C:\\Program Files\\Python311\\pythonw.exe" scripts/hidden-node.py ...)

Exit code is node's own. Args are passed through untouched, so `--` is not needed.
"""
from __future__ import annotations

import shutil
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from lib import hidden_exec  # noqa: E402


def main(argv: list[str]) -> int:
    # Child output is decoded as UTF-8 below. Re-emit it through UTF-8 too;
    # otherwise a Python parent using the Windows CP1252 default can crash
    # after the child has completed and discard the captured result.
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if reconfigure:
            reconfigure(encoding="utf-8", errors="replace")
    if not argv:
        print("hidden-node: nothing to run", file=sys.stderr)
        return 2
    # `node` must be resolved to an absolute image: CreateProcess searches PATH
    # for the literal name, so a bare "node" without ".exe" is WinError 2
    # (measured on this box). A leading "node"/"node.exe" in argv is optional.
    if argv[0] in ("node", "node.exe"):
        argv = argv[1:]
        if not argv:
            print("hidden-node: node needs a script", file=sys.stderr)
            return 2
    exe = shutil.which("node.exe") or shutil.which("node")
    if not exe:
        print("hidden-node: node.exe not on PATH", file=sys.stderr)
        return 2
    # capture and re-emit: a pythonw parent has no reliable stdout handle of its
    # own, so node's inherited output can be lost (measured). Capture, forward.
    # fail-fast-ok: transport wrapper forwards the caller's timeout=; it cannot invent one
    proc = subprocess.run(  # impl-gate: allow-SUBPROCESS-NO-TIMEOUT - the launched program IS the job; a ceiling here would kill legitimate long work

        [exe, *argv], capture_output=True, text=True,
        encoding="utf-8", errors="replace", **hidden_exec.no_window_kwargs({}),
    )
    sys.stdout.write(proc.stdout or "")
    sys.stderr.write(proc.stderr or "")
    return int(proc.returncode)


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
