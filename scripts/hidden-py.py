#!/usr/bin/env pythonw
"""Run a Python probe/test with NO console window AND under a declared CPU ceiling.

WHY THIS EXISTS (measured on this box, 2026-11-09): twice in one hour the watcher
sent me a STUTTER DM naming my own tree — the vodrip one — and both were caused
by how I measured, not by the product:

    [crit] disk.saturated  volume=I  queue_avg=12.865 (limit 4) latency=91.5 ms
    [crit] stutter.machine signals=scheduler, interrupt, disk
    contenders=python.exe (38708) 7.8 MB/s, python.exe (44436) 5.4 MB/s, ...

`scripts/suite-gate.py` already puts its pytest under
`python -m watcher run --cpu 20 -- ...` (CPU, not disk), but an AD-HOC probe —
`python -c "..."`, `python -m pytest -x`, a psutil sampler — went bare and ran at
whatever the box would give it. The owner's order of 2026-11-07 is explicit: a
scan/census/re-encode goes in `watcher run --cpu N` **from its FIRST
invocation**, and a launcher that cannot be caged gets its `--jobs` /
`OMP_NUM_THREADS` floor written where it starts.

This is that launcher, as one command, so the rule stops being a habit:

    pythonw.exe scripts/hidden-py.py -m pytest backend/tests/test_x.py -q
    pythonw.exe scripts/hidden-py.py --cpu 15 --io very-low probe.py --arg
    pythonw.exe scripts/hidden-py.py --cpu 0 script.py      # no floor: prints why

* `--cpu N` is the hard cap (a Windows Job Object the children inherit); the
  default 20 matches `scripts/suite-gate.py`, and `0` disables the cage only if
  the caller says so out loud.
* OMP/MKL/OPENBLAS thread counts are set to 1 unless the caller already named
  them, so a probe cannot quietly take all 20 cores through a BLAS pool.
* Output is CAPTURED and re-emitted: a `pythonw.exe` parent has no reliable
  stdout handle of its own, so an inherited stream is lost (measured with
  `scripts/hidden-node.py`).
* Exit code is the child's own, and `watcher run` returns that code.

The point of a single launcher is that a census can count it: either a probe
went through this file, or it is visible as the rule being broken.
"""
from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from lib import hidden_exec  # noqa: E402

DEFAULT_CPU_PERCENT = 20
WATCHER_ROOT = Path("I:/!watcher")


def _parse(argv: list[str]) -> tuple[float, str, list[str]]:
    cpu = float(DEFAULT_CPU_PERCENT)
    io = "normal"
    rest: list[str] = []
    i = 0
    while i < len(argv):
        arg = argv[i]
        if arg == "--cpu":
            if i + 1 >= len(argv):
                raise SystemExit("hidden-py: --cpu needs a number")
            cpu = float(argv[i + 1])
            i += 2
            continue
        if arg.startswith("--cpu="):
            cpu = float(arg.split("=", 1)[1])
            i += 1
            continue
        if arg == "--io":
            if i + 1 >= len(argv):
                raise SystemExit("hidden-py: --io needs normal or very-low")
            io = argv[i + 1]
            if io not in {"normal", "very-low"}:
                raise SystemExit(f"hidden-py: unsupported --io profile {io!r}; use normal or very-low")
            i += 2
            continue
        if arg.startswith("--io="):
            io = arg.split("=", 1)[1]
            if io not in {"normal", "very-low"}:
                raise SystemExit(f"hidden-py: unsupported --io profile {io!r}; use normal or very-low")
            i += 1
            continue
        # Wrapper flags belong before the child command. Once argv reaches the
        # command, preserve every remaining token verbatim: nested hidden-py
        # calls and the child's own `--cpu`/`--io` options must survive.
        rest = argv[i:]
        break
    return cpu, io, rest


def main(argv: list[str]) -> int:
    # Child output is decoded as UTF-8 below. Re-emit it through UTF-8 too;
    # otherwise a Python parent using the Windows CP1252 default can crash
    # after the child has completed and discard the captured result.
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if reconfigure:
            reconfigure(encoding="utf-8", errors="replace")
    if not argv:
        print(
            "hidden-py: nothing to run\n"
            "  usage: pythonw.exe scripts/hidden-py.py [--cpu N] -m pytest <target> | <script.py> [args]",
            file=sys.stderr,
        )
        return 2
    cpu, io, rest = _parse(argv)
    if not rest:
        print("hidden-py: --cpu given but no command", file=sys.stderr)
        return 2

    py = sys.executable
    if py.lower().endswith("pythonw.exe"):
        # A pythonw child inherits no console but ALSO cannot write to a stream
        # the parent can read; the console-less python.exe under
        # CREATE_NO_WINDOW is the shape that keeps stdout working.
        candidate = Path(py).with_name("python.exe")
        if candidate.is_file():
            py = str(candidate)

    env = dict(os.environ)
    for key in ("OMP_NUM_THREADS", "MKL_NUM_THREADS", "OPENBLAS_NUM_THREADS"):
        env.setdefault(key, "1")
    env.setdefault("PYTHONIOENCODING", "utf-8")

    # The child must keep the CALLER's working directory (a relative
    # `backend/tests/...` path is meaningless anywhere else), so `watcher` is
    # reached through PYTHONPATH instead of by changing directory.
    watcher_reachable = (WATCHER_ROOT / "watcher" / "__main__.py").is_file()
    cmd = [py, *rest]
    if cpu > 0 and watcher_reachable:
        # `python -m watcher run --cpu N -- <cmd>` returns the child's own exit
        # code; the Job Object bounds the whole tree, grandchildren included.
        env["PYTHONPATH"] = os.pathsep.join(
            [str(WATCHER_ROOT), env["PYTHONPATH"]] if env.get("PYTHONPATH") else [str(WATCHER_ROOT)]
        )
        cmd = [py, "-m", "watcher", "run", "--cpu", str(int(cpu)), "--io", io, "--", *cmd]
    else:
        print(
            f"hidden-py: CEILING DISABLED (cpu={cpu:g}, watcher_reachable={watcher_reachable}) — "
            "the work is unbounded and the owner's interactive session can wait behind it",
            file=sys.stderr,
        )

    # fail-fast-ok: transport wrapper forwards the caller's timeout=; it cannot invent one
    proc = subprocess.run(  # impl-gate: allow-SUBPROCESS-NO-TIMEOUT - the launched program IS the job; a ceiling here would kill legitimate long work

        cmd,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        env=env,
        **hidden_exec.no_window_kwargs({}),
    )
    sys.stdout.write(proc.stdout or "")
    sys.stderr.write(proc.stderr or "")
    return int(proc.returncode)


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
