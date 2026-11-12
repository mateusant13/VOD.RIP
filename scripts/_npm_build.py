"""The child `scripts/build-capped.py` runs inside `scripts/hidden-py.py --cpu N`.

Split out for one reason: the ceiling launcher takes a SCRIPT (`-m module` or a
path), not an argv chain, so the npm invocation needs a file of its own. It does
nothing but run the build in the repo root and print npm's tail.
"""
from __future__ import annotations

import shutil
import subprocess

from lib import hidden_exec  # repo-local hidden launcher (no console window)
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def main() -> int:
    npm = shutil.which("npm.cmd") or shutil.which("npm") or "npm"
    proc = hidden_exec.run([npm, "run", "build-copy"], cwd=str(ROOT), capture_output=True, text=True, shell=False)
    out = ((proc.stdout or "") + (proc.stderr or "")).strip().splitlines()
    if out:
        print(out[-1])
    return proc.returncode


if __name__ == "__main__":
    sys.exit(main())
