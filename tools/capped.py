#!/usr/bin/env python3
"""capped — run one command inside a CPU-capped Windows Job Object.

Owner order (watcher DM, 2026-11-08): *"A pytest, a build, a maintenance sweep
and a benchmark all go through it ... state the ceiling as a NUMBER."* A suite
or a build in this repo must never be able to make the owner's interactive work
wait; the ceiling lives here, in the thing that spends.

    py -3 tools/capped.py --cpu 40 -- py -3 -m pytest backend/tests -q
    py -3 tools/capped.py -- py -3 -m pytest backend/tests -q   # 40% default
    py -3 tools/capped.py --cpu 0 -- <cmd>                      # no ceiling

Why a Job Object and not a pacer thread: the limit is enforced by Windows for
the whole child tree (grandchildren inherit it), it costs no extra CPU, and it
is invisible to the child — no wrapper flags to forget. The mechanism is the
same one `backend/services/hidden_spawn.py` uses for the app's own children, so
there is exactly one implementation of the ceiling in this repo.

Exit code is the CHILD's own exit code (0..255), so a caller can keep using it
in a pipeline. 125 = the launcher itself could not start the child, 126 = the
Job Object could not be created (the ceiling is not in force, so this refuses
rather than running uncapped).
"""
from __future__ import annotations

import argparse
import os
import subprocess
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
BACKEND = REPO / "backend"
sys.path.insert(0, str(BACKEND))

DEFAULT_CPU_PERCENT = 40


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(
        description="Run a command under a hard CPU ceiling (Windows Job Object).",
        epilog="Exit code is the child's own; 125 = could not start, 126 = no ceiling available.",
    )
    ap.add_argument("--cpu", type=int, default=DEFAULT_CPU_PERCENT,
                    help=f"percent of the box the child tree may use (default {DEFAULT_CPU_PERCENT}; 0 = no ceiling)")
    ap.add_argument("cmd", nargs=argparse.REMAINDER,
                    help="the command to run, after --")
    args = ap.parse_args(argv)

    cmd = args.cmd
    if cmd and cmd[0] == "--":
        cmd = cmd[1:]
    if not cmd:
        ap.error("nothing to run: pass `-- <command>`")

    percent = max(0, min(100, int(args.cpu)))
    if sys.platform == "win32" and percent > 0:
        os.environ["VODRIP_JOB_CPU_PERCENT"] = str(percent)
        from services import hidden_spawn as spawn  # the one ceiling implementation

        job = spawn._job()  # noqa: SLF001 - the launcher must refuse without a job
        if job is None:
            print("capped: CANNOT-MEASURE — the Job Object could not be created, "
                  "refusing to run the command uncapped", file=sys.stderr)
            return 126
        print(f"capped: {percent}% CPU hard cap (Job Object) — {' '.join(cmd[:3])}...",
              file=sys.stderr)
        # OUTPUT: a child spawned with a hidden STARTUPINFO does NOT inherit the
        # console handles (measured: its stdout is silently dropped), so the
        # launcher pumps the child's output itself instead of relying on
        # inheritance.
        try:
            proc = spawn.Popen(
                cmd, cwd=str(REPO),
                stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                text=True, errors="replace", bufsize=1,
            )
        except OSError as exc:
            print(f"capped: could not start the command: {exc}", file=sys.stderr)
            return 125
        assert proc.stdout is not None
        for line in proc.stdout:
            sys.stdout.write(line)
        sys.stdout.flush()
        return proc.wait()
    elif percent > 0:
        print(f"capped: no Job Object on {sys.platform}; running WITHOUT a ceiling "
              f"(declared {percent}% cannot be enforced)", file=sys.stderr)

    try:
        return subprocess.call(cmd, cwd=str(REPO))
    except OSError as exc:
        print(f"capped: could not start the command: {exc}", file=sys.stderr)
        return 125


if __name__ == "__main__":
    sys.exit(main())
