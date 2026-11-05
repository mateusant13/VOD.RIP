#!/usr/bin/env python3
"""Measure this pane's process/thread/RSS footprint and refuse it past a ceiling.

Why (owner complaint, 2026-11-05): this pane was measured at 33 processes /
661 threads / 2.28 GB RSS, "20 threads per process, twice any other pane", while
the box was at 86.6 % CPU with the interactive latency p99 at 3.7 s. The question
the owner asked is not "how many threads exist" but "which of them are still
doing work, and what stops the number from growing again tomorrow".

Background-job leftovers are the mechanism: every finished lane, every pytest
run and every headless Chromium that was never closed keeps its threads. A
survey that only prints numbers gets read once. So this tool has a CEILING and a
non-zero exit: it is a check you can put in front of a heavy run and after a
cleanup, and `--root` defaults to the current session's own host process, so it
reports the pane it is run from, not the machine.

Ceilings (measured on this box, 2026-11-05; see receipt §171):
  * 24 threads per process - a python/uvicorn process idles at 4-6, the omp bun
    host at ~50-78 (it is the host, not a worker), Chromium at 15-55 per role.
  * 320 threads total for the pane - the state after the cleanup below was 240
    with a lane running and 114 with nothing running.
  * 2.0 GB RSS - the pane was at 1.37 GB idle and 2.28 GB with a falsifier run.

Usage:
  py -3 scripts/pane-threads.py                 # table + ceiling verdict
  py -3 scripts/pane-threads.py --json          # machine-readable
  py -3 scripts/pane-threads.py --kill-orphans  # close leftover managed browsers
  py -3 scripts/pane-threads.py --root 1234     # measure a specific host pid

Exit: 0 under every ceiling · 2 over one · 3 the root could not be resolved.
"""
from __future__ import annotations

import argparse
import collections
import json
import os
import sys
import time

MAX_THREADS_PER_PROC = 24
MAX_THREADS_TOTAL = 320
MAX_RSS_GB = 2.0

# A process that is only a host for the agent runtime: it is allowed more threads
# than a worker, because it owns the event loop for every tool call in the pane.
HOST_THREAD_ALLOWANCE = {"bun.exe": 90, "omp.exe": 8}


def _import_psutil():
    try:
        import psutil  # noqa: PLC0415 - optional dependency, checked at use
        return psutil
    except ImportError:
        print("psutil is not installed: py -3 -m pip install psutil", file=sys.stderr)
        raise SystemExit(3)


def resolve_root(psutil, explicit):
    """The session host: the nearest ancestor that is an omp/bun host process."""
    if explicit:
        return psutil.Process(explicit)
    proc = psutil.Process(os.getpid())
    while proc is not None:
        if proc.name().lower() in ("omp.exe",):
            return proc
        try:
            parent = proc.parent()
        except Exception:
            parent = None
        if parent is None or parent.pid in (0, 4):
            break
        proc = parent
    return psutil.Process(os.getpid())


def census(psutil, root):
    procs = [root] + root.children(recursive=True)
    rows = []
    for proc in procs:
        try:
            rows.append(
                {
                    "pid": proc.pid,
                    "name": proc.name(),
                    "threads": proc.num_threads(),
                    "rss_mb": round(proc.memory_info().rss / 1e6, 1),
                    "age_s": int(time.time() - proc.create_time()),
                    "cmd": " ".join(proc.cmdline())[:120],
                }
            )
        except Exception:
            continue
    return rows


def kill_managed_browsers(psutil, root):
    """Close the headless Chromium trees this runtime opened and never closed.

    The managed browser is a SHARED daemon: releasing the last tab does not stop
    it, so after a falsifier run it stays as 5-6 processes / ~150 threads until
    something kills it. Only the omp-owned profile is touched - the owner's own
    Chrome never matches.
    """
    killed = []
    for proc in [root] + root.children(recursive=True):
        try:
            if proc.name().lower() != "chrome.exe":
                continue
            cmd = " ".join(proc.cmdline())
            if "omp.browser.headless.profile" not in cmd or "--type=" in cmd:
                continue
            for child in proc.children(recursive=True):
                child.kill()
            proc.kill()
            killed.append(proc.pid)
        except Exception:
            continue
    return killed


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=int, default=0, help="host pid to measure")
    parser.add_argument("--json", action="store_true", help="machine-readable output")
    parser.add_argument("--kill-orphans", action="store_true", help="close leftover managed browsers")
    parser.add_argument("--max-threads-per-proc", type=int, default=MAX_THREADS_PER_PROC)
    parser.add_argument("--max-threads", type=int, default=MAX_THREADS_TOTAL)
    parser.add_argument("--max-rss-gb", type=float, default=MAX_RSS_GB)
    args = parser.parse_args(argv)

    psutil = _import_psutil()
    root = resolve_root(psutil, args.root)
    killed = kill_managed_browsers(psutil, root) if args.kill_orphans else []
    if killed:
        time.sleep(1.5)
    rows = census(psutil, root)

    total_threads = sum(r["threads"] for r in rows)
    total_rss = sum(r["rss_mb"] for r in rows) / 1000.0

    by_name = collections.defaultdict(lambda: {"procs": 0, "threads": 0, "rss_mb": 0.0})
    for row in rows:
        agg = by_name[row["name"]]
        agg["procs"] += 1
        agg["threads"] += row["threads"]
        agg["rss_mb"] += row["rss_mb"]

    over = []
    for name, agg in by_name.items():
        per = agg["threads"] / agg["procs"]
        allowance = HOST_THREAD_ALLOWANCE.get(name, args.max_threads_per_proc)
        if per > allowance:
            over.append(f"{name}: {per:.1f} threads/proc > {allowance}")
    if total_threads > args.max_threads:
        over.append(f"pane: {total_threads} threads > {args.max_threads}")
    if total_rss > args.max_rss_gb:
        over.append(f"pane: {total_rss:.2f} GB RSS > {args.max_rss_gb}")

    payload = {
        "root_pid": root.pid,
        "root_name": root.name(),
        "procs": len(rows),
        "threads": total_threads,
        "rss_gb": round(total_rss, 2),
        "killed_browsers": killed,
        "over": over,
        "by_name": {k: {kk: (round(vv, 1) if isinstance(vv, float) else vv) for kk, vv in v.items()} for k, v in by_name.items()},
        "top": sorted(rows, key=lambda r: -r["threads"])[:12],
    }
    if args.json:
        print(json.dumps(payload, indent=1))
    else:
        print(f"pane root: {root.name()} pid={root.pid}")
        if killed:
            print(f"closed {len(killed)} leftover managed browser tree(s): {killed}")
        print(f"procs={len(rows)} threads={total_threads} rss={total_rss:.2f}GB")
        print(f"{'name':16s} {'procs':>5s} {'threads':>7s} {'th/proc':>8s} {'rss MB':>8s}")
        for name, agg in sorted(by_name.items(), key=lambda kv: -kv[1]["threads"]):
            print(
                f"{name[:16]:16s} {agg['procs']:5d} {agg['threads']:7d} "
                f"{agg['threads'] / agg['procs']:8.1f} {agg['rss_mb']:8.1f}"
            )
        print("top processes by threads:")
        for row in payload["top"]:
            print(f"  {row['name'][:14]:14s} pid={row['pid']:6d} th={row['threads']:4d} "
                  f"rss={row['rss_mb']:7.1f}MB age={row['age_s']:6d}s  {row['cmd'][:70]}")
        print("CEILING: " + ("; ".join(over) if over else "ok"))
    return 2 if over else 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
