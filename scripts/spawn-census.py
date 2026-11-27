"""Count process CREATIONS under one process tree, without admin and without spawning.

Why (measured 2026-11-08): the owner's box stutters while the backend suite runs and
a watcher DM attributed ``219.04 creations/s`` to the ``herdr.exe`` tree, whose own
CPU was ~1 % of a core. The producer was not the pane host but the children the suite
starts; ``interrupt=12.698 % of cpu time`` is what a spawn storm costs the machine even
when the spawns are cheap. You cannot cut a rate you have not counted, so this file is
the count.

It is a POLLER of ``psutil.Process.children(recursive=True)``: no ETW (needs admin, not
granted here), no kernel provider, no console. A process that lives shorter than one
poll interval is invisible to every non-privileged instrument on Windows, so the
interval defaults to 50 ms and the number is a FLOOR - but the SAME floor before and
after a change, which is what makes the comparison mean something.

TWO MODES, and the first is the one to use:

  --run  the instrument LAUNCHES the workload itself and censuses the child it owns.
         The root is ``Popen.pid``, so there is no search by command line and nothing
         to confuse with the launcher (see the note below). This is the mode the
         receipts quote. It spawns exactly one child - the workload - and counts only
         that child's descendants, so the instrument never counts itself.

             py -3 scripts/spawn-census.py --run --json runs/x.json -- \
                 py -3 scripts/suite-gate.py backend/tests

  --root-match  census an ALREADY-RUNNING tree by matching a substring of its command
         line. Kept for a tree someone else launched. It is the mode that bit me
         (2026-11-08): launched as ``py -3 scripts/spawn-census.py --root-match
         suite-gate.py``, the census's OWN command line carries the needle - and so
         does ``py.exe``, a different pid from the ``python.exe`` it runs as - so the
         first version censused its own launcher (1 creation in 60 s) while the suite
         ran unobserved. It now excludes itself, its ancestors and any cmdline naming
         this file; use --run when you can.

Output: ``creations/s`` peak (busiest 1 s bucket), mean, total creations, the top
parents by count with their command lines, and the top CHILD command lines - which is
how a creation is attributed to a ``file:line``: the child's argv names the test's own
code.
"""
from __future__ import annotations

import argparse
import json
import os
import shlex
import subprocess
import sys
import time
from collections import Counter, defaultdict
from pathlib import Path

import psutil

sys.path.insert(0, str(Path(__file__).resolve().parent / "lib"))
from hidden_exec import no_window_kwargs  # noqa: E402


def _cmdline_of(proc) -> str:
    try:
        return " ".join(proc.cmdline())
    except psutil.Error:
        return ""


def _name_of(proc) -> str:
    try:
        return proc.name()
    except psutil.Error:
        return "?"


def find_root(match: str, deadline: float) -> psutil.Process | None:
    """The FIRST process whose command line carries `match`, never this file's tree."""
    excluded: set[int] = set()
    try:
        me = psutil.Process()
        excluded.add(me.pid)
        excluded.update(p.pid for p in me.parents())
    except psutil.Error:
        excluded.add(os.getpid())
    while time.time() < deadline:
        for pid in psutil.pids():
            if pid in excluded:
                continue
            try:
                cmd = _cmdline_of(psutil.Process(pid))
            except psutil.Error:
                continue
            if "spawn-census.py" in cmd:
                continue
            if match in cmd:
                return psutil.Process(pid)
        time.sleep(0.1)
    return None


def census(root: psutil.Process, interval: float, seconds: float, grace: float,
           finished=None) -> dict:
    """Sample `root`'s tree; every PID seen for the first time is one creation.

    `finished` is an optional predicate: skip the root-liveness check and stop (after
    `grace`) once it returns True. The --run mode passes the owned child's exitcode.
    """
    t0 = time.time()
    deadline = t0 + seconds
    seen: set[int] = set()
    meta: dict[int, tuple[str, str, int]] = {}

    buckets: Counter[int] = Counter()                    # second-index -> creations
    parent_counts: Counter[tuple[str, str]] = Counter()  # (name, cmdline) -> creations
    child_cmds: Counter[tuple[str, str]] = Counter()     # (name, cmdline) -> creations
    family: dict[str, Counter[str]] = defaultdict(Counter)
    records: list[dict] = []  # per-creation: when, which pid, whose parent

    root_gone_at: float | None = None
    samples = 0
    while time.time() < deadline:
        try:
            descendants = root.children(recursive=True)
        except psutil.Error:
            descendants = []
            root_gone_at = root_gone_at or time.time()
        if root_gone_at is None:
            try:
                gone = finished() if finished is not None else not root.is_running()
            except psutil.Error:
                gone = True
            if gone:
                root_gone_at = time.time()
        if root_gone_at is not None and time.time() - root_gone_at > grace:
            break
        bucket = int(time.time() - t0)
        for proc in descendants:
            pid = proc.pid
            if pid in seen:
                continue
            # Count FIRST. A child that dies between `children()` and `ppid()` is
            # still a creation (measured: NoSuchProcess from .ppid() on a 0.35 s
            # child killed the whole census). Metadata is best-effort, the count is not.
            seen.add(pid)
            buckets[bucket] += 1
            try:
                name, cmd, ppid = _name_of(proc), _cmdline_of(proc), proc.ppid()
            except psutil.Error:
                name, cmd, ppid = "?", "", 0
            meta[pid] = (name, cmd, ppid)
            records.append({"t": bucket, "pid": pid, "name": name,
                            "cmdline": cmd[:200], "ppid": ppid})
            try:
                pname, pcmd = meta.get(ppid, (None, None))[:2]
                if pname is None:
                    try:
                        pp = psutil.Process(ppid)
                        pname, pcmd = _name_of(pp), _cmdline_of(pp)
                        meta[ppid] = (pname, pcmd, pp.ppid())
                    except psutil.Error:
                        pname, pcmd = "?", ""
                parent_counts[(pname, pcmd[:160])] += 1
                child_cmds[(name, cmd[:200])] += 1
                family[pname + " " + pcmd[:80]][name] += 1
            except Exception:  # noqa: BLE001 - attribution must never stop the count
                parent_counts[("?", "")] += 1
        samples += 1
        time.sleep(interval)

    elapsed = max(time.time() - t0, 1e-9)
    peak = max(buckets.values()) if buckets else 0
    return {
        "seconds_watched": round(elapsed, 2),
        "samples": samples,
        "total_creations": len(seen),
        "mean_creations_per_s": round(len(seen) / elapsed, 2),
        "peak_creations_per_s": peak,
        "busiest_second": max(buckets, key=buckets.get) if buckets else None,
        "top_parents": [
            {"parent": name, "cmdline": cmd, "creations": n}
            for (name, cmd), n in parent_counts.most_common(20)
        ],
        "top_children_by_cmdline": [
            {"child": name, "cmdline": cmd, "creations": n}
            for (name, cmd), n in child_cmds.most_common(25)
        ],
        "series": [[sec, n] for sec, n in sorted(buckets.items())],
        "records": records,
        "families": {
            parent: dict(children.most_common(5)) for parent, children in
            sorted(family.items(), key=lambda kv: -sum(kv[1].values()))[:10]
        },
    }


def _report(result: dict, json_path: str | None) -> None:
    print("creations/s peak : %d   (busiest second %s)"
          % (result["peak_creations_per_s"], result["busiest_second"]))
    print("mean creations/s : %.2f over %.1f s"
          % (result["mean_creations_per_s"], result["seconds_watched"]))
    print("total creations  : %d" % result["total_creations"])
    print("top parents by count:")
    for row in result["top_parents"][:10]:
        print("  %5d  %s :: %s" % (row["creations"], row["parent"], row["cmdline"][:110]))
    print("top CHILDREN by cmdline (what was actually created):")
    for row in result["top_children_by_cmdline"][:10]:
        print("  %5d  %s :: %s" % (row["creations"], row["child"], row["cmdline"][:110]))
    if json_path:
        with open(json_path, "w", encoding="utf-8") as fh:
            json.dump(result, fh, indent=2)
        print("json: %s" % json_path)


def main(argv: list[str]) -> int:
    ap = argparse.ArgumentParser(add_help=True)
    ap.add_argument("--run", action="store_true",
                    help="launch the trailing command and census it (use `-- cmd...`)")
    ap.add_argument("cmd", nargs=argparse.REMAINDER,
                    help="the workload command, after `--`")
    ap.add_argument("--root-match", default=None,
                    help="census an already-running tree by cmdline substring")
    ap.add_argument("--seconds", type=float, default=3600.0,
                    help="hard stop for the whole watch")
    ap.add_argument("--interval", type=float, default=0.05,
                    help="poll interval; a shorter-lived child is invisible")
    ap.add_argument("--grace", type=float, default=2.0,
                    help="keep sampling this long after the root exits")
    ap.add_argument("--json", default=None, help="write the result here")
    args = ap.parse_args(argv)

    if bool(args.run) == bool(args.root_match):
        print("spawn-census: give exactly one of --run or --root-match", file=sys.stderr)
        return 2

    if args.run:
        cmd = [c for c in args.cmd if c != "--"]
        if not cmd:
            print("spawn-census: --run needs a command after `--`", file=sys.stderr)
            return 2
        print("spawn-census: launching %s" % " ".join(shlex.quote(c) for c in cmd))
        child = subprocess.Popen(cmd, **no_window_kwargs({}))
        result = census(psutil.Process(child.pid), args.interval, args.seconds, args.grace,
                        finished=lambda: child.poll() is not None)
        rc = child.wait(timeout=max(60.0, float(args.seconds) + 300.0))
        result["root"] = {"pid": child.pid, "name": os.path.basename(cmd[0]),
                          "cmdline": " ".join(cmd)[:300]}
        result["workload_exit_code"] = rc
        _report(result, args.json)
        print("workload rc      : %d" % rc)
        return rc

    root = find_root(args.root_match, time.time() + 60.0)
    if root is None:
        print("spawn-census: no process with %r in its cmdline within 60 s"
              % args.root_match, file=sys.stderr)
        return 3
    print("spawn-census: root pid=%d %s" % (root.pid, _name_of(root)))
    result = census(root, args.interval, args.seconds, args.grace)
    result["root"] = {"pid": root.pid, "name": _name_of(root),
                      "cmdline": _cmdline_of(root)[:300]}
    _report(result, args.json)
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
