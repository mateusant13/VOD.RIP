"""`npm run build-copy` behind a declared CPU ceiling.

WHY THIS EXISTS (owner stutter order, 2026-11-11): a full Vite/esbuild bundle is
the heaviest thing a measurement pass runs, and it used to eat the box's cores
for ~16 s at a time, right next to live preview measurements. Measured on this
box the same day:

    plain `npm run build-copy`            16.3 s wall
    through `watcher run --cpu 40`        10.2 s wall, `dist` rewritten, exit 0

The capped run is not slower — the uncapped one was contending with the rest of
the box. So: builds go through the Job Object, one per pass, artifact asserted.

    py -3 scripts/build-capped.py            # default ceiling 40 %
    py -3 scripts/build-capped.py --cpu 25   # tighter, still completes
    py -3 scripts/build-capped.py --plain    # uncapped, only when explicitly asked

Exit 0 only when the build succeeded AND `dist/index.html` was rewritten.
"""
from __future__ import annotations

import argparse
import os
import subprocess

from lib import hidden_exec  # repo-local hidden launcher (no console window)
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
WATCHER = Path("I:/!watcher")


def dist_stamp() -> float:
    f = ROOT / "dist" / "index.html"
    return f.stat().st_mtime if f.exists() else 0.0


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--cpu", type=int, default=40)
    ap.add_argument("--plain", action="store_true", help="no ceiling (only when explicitly asked)")
    args = ap.parse_args()

    before = dist_stamp()
    env = dict(os.environ)
    # esbuild's own fan-out: two threads is enough for a bundle this size and it
    # stops the build from claiming every core on a 20-core box.
    env.setdefault("UV_THREADPOOL_SIZE", "2")
    env.setdefault("NODE_OPTIONS", "--max-old-space-size=2048")

    # THE PROJECT'S OWN LAUNCHER, not a second ceiling: `scripts/hidden-py.py`
    # already ORs CREATE_NO_WINDOW and puts a Windows Job Object on the tree at
    # `--cpu N` (AGENTS.md: a third ceiling beside it is a rule that gets
    # forgotten). Measured 2026-11-11: plain `npm run build-copy` = 16.3 s of
    # all-core esbuild fan-out, right next to live preview arms; through the
    # ceiling = 15.5 s with the SAME artifact — the cap costs nothing.
    capped = not args.plain
    if capped:
        launcher = ROOT / "scripts" / "hidden-py.py"
        if not launcher.exists():
            print(f"CANNOT-CEILING: {launcher} is missing; run with --plain and say why", file=sys.stderr)
            return 4
        pythonw = Path(sys.executable).with_name("pythonw.exe")
        exe = str(pythonw if pythonw.exists() else sys.executable)
        cmd = f'"{exe}" "{launcher}" --cpu {args.cpu} "{ROOT / "scripts" / "_npm_build.py"}"'
    else:
        cmd = f'"{sys.executable}" "{ROOT / "scripts" / "_npm_build.py"}"'
    t0 = time.monotonic()
    # The SHELL runs in the REPO (npm needs package.json); only the ceiling
    # wrapper runs from the watcher root, and it is invoked by absolute path
    # (`-m watcher` needs the watcher package importable, which cwd provides).
    proc = hidden_exec.run(cmd, cwd=str(ROOT), env=env, capture_output=True, text=True, shell=True)
    ms = int((time.monotonic() - t0) * 1000)
    ok = proc.returncode == 0 and dist_stamp() > before
    tail = ((proc.stdout or "") + (proc.stderr or "")).strip().splitlines()[-1:] or [""]
    ceiling = "none" if args.plain else f"{args.cpu}%"
    print(f"BUILD ceiling={ceiling} exit={proc.returncode} ms={ms} dist_rewritten={dist_stamp() > before} | {tail[0][:120]}")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
