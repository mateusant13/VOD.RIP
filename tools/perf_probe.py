#!/usr/bin/env python3
"""perf_probe - one instrument for the click path, adapted from the fleet's
performance tooling (I:/!manager/tools/performance-gate.py, G:/superharness/
scripts/observer.sh + cpu-guard.ps1).

WHY THIS EXISTS
---------------
Every performance hunt in this repo re-derived the same two things by hand:
(1) a profile of the running API, and (2) a before/after number on the same
payload. The py-spy JSON analysis in particular was rewritten twice in one
session and both times the first attempt was wrong (it read only
``profiles[activeProfileIndex]`` and printed 6 samples out of 2 750).

The fleet already solved the shapes this needs:
* ``observer.sh`` records CURVES, not snapshots, into an append-only ledger, so
  a regression shows as a change over time instead of a single number nobody
  can compare to anything;
* ``cpu-guard.ps1`` classifies a level as sustained only after N consecutive
  readings;
* ``performance-gate.py`` owns admission - this tool never starts heavy work,
  it only measures what is already running.

SUBCOMMANDS
-----------
  snap --label L [--pid P]   append one row (cpu, threads, rss, commit, disk)
                             to runs/perf-ledger.jsonl and print it
  spy --pid P [--seconds S]  py-spy at 200 Hz, aggregated over EVERY thread
                             profile, SELF and INCLUSIVE, ranked
  ab --cmd A --cmd B         run two commands alternately (A,B,B,A) and print
                             CPU and wall for each, so two pairs, not one
  report [--last N]          the ledger as a table with per-column deltas

EXIT CODES
----------
  0  measured        1  usage/measurement error        3  tool missing

the box-level numbers come from psutil already in requirements; the
TLS/CPU attribution comes from py-spy (optional, already installed globally).
Upgrade path if a third consumer appears: fold ``spy`` into an MCP tool.
"""
from __future__ import annotations

import logging

logger = logging.getLogger(__name__)


import argparse
import json
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
LEDGER = ROOT / "runs" / "perf-ledger.jsonl"

# Every child process goes through the one hidden launcher: py-spy and the A/B
# commands are console programs, and a console program started from a host with
# no console (agent service, scheduled task) shows a window on the desktop.
sys.path.insert(0, str(ROOT / "scripts" / "lib"))
from hidden_exec import no_window_kwargs  # noqa: E402


def _psutil():
    try:
        import psutil
    except ImportError:  # pragma: no cover - psutil is a backend requirement
        sys.stderr.write("perf_probe: psutil is not importable\n")
        raise SystemExit(3)
    return psutil


def _disk_latency_ms(psutil) -> float | None:
    """Mean physical-disk write latency, the fleet gate's own signal."""
    try:
        counters = psutil.disk_io_counters(perdisk=False)
        if not counters:
            return None
        # A single cumulative average, not a delta: this tool snapshots.
        write_ms = counters.write_time / counters.write_count * 1000 if counters.write_count else 0.0
        return round(write_ms, 2)
    except Exception as _swallowed:
        logger.debug("write-time counter probe skipped: %s", _swallowed)
        return None


def cmd_snap(args) -> int:
    psutil = _psutil()
    pid = args.pid or _api_pid(psutil)
    procs = []
    if pid:
        try:
            p = psutil.Process(pid)
            with p.oneshot():
                procs.append(
                    {
                        "pid": pid,
                        "cpu_pct": round(p.cpu_percent(interval=0.5), 1),
                        "threads": p.num_threads(),
                        "rss_mb": round(p.memory_info().rss / (1024 * 1024), 1),
                    }
                )
        except psutil.Error:
            pass
    vm = psutil.virtual_memory()
    sw = psutil.swap_memory()
    row = {
        "ts": time.strftime("%Y-%m-%dT%H:%M:%S"),
        "label": args.label,
        "procs": procs,
        "sys_cpu_pct": psutil.cpu_percent(interval=0.2),
        "mem_used_mb": round(vm.used / (1024 * 1024), 1),
        "commit_mb": round((vm.used + sw.used) / (1024 * 1024), 1),
        "disk_write_ms": _disk_latency_ms(psutil),
    }
    LEDGER.parent.mkdir(parents=True, exist_ok=True)
    with LEDGER.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(row, ensure_ascii=False) + "\n")
    print(json.dumps(row, ensure_ascii=False))
    return 0


def _api_pid(psutil) -> int | None:
    """The uvicorn process serving this repo, by cwd - never another project's."""
    best: tuple[int, int] | None = None
    for p in psutil.process_iter(["pid", "name", "cmdline"]):
        try:
            cmd = " ".join(p.info["cmdline"] or [])
        except (psutil.Error, TypeError):
            continue
        # The server runs as `python run.py` from <repo>/backend; a worktree
        # lane runs the same file from its own backend dir - both are this
        # repo's, another project's uvicorn is not.
        if not (("uvicorn" in cmd and "backend" in cmd) or "run.py" in cmd):
            continue
        try:
            cwd = Path(p.cwd())
            if cwd not in (ROOT, ROOT / "backend") and ROOT not in cwd.parents:
                continue
            # Several uvicorn-shaped processes are alive at once (reloaders,
            # shims, worktree APIs). The server is the one holding the RSS and
            # the thread pool; picking the first match measured a 10 MB shim.
            rss = p.memory_info().rss
        except (psutil.Error, OSError):
            continue
        if best is None or rss > best[1]:
            best = (p.info["pid"], rss)
    return best[0] if best else None


def cmd_spy(args) -> int:
    if not args.pid:
        args.pid = _api_pid(_psutil()) or 0
    if not args.pid:
        sys.stderr.write("perf_probe: no API process found; pass --pid\n")
        return 1
    exe = shutil.which("py-spy")
    if not exe:
        sys.stderr.write("perf_probe: py-spy not on PATH\n")
        return 3
    out = ROOT / "tmp" / f"perfspy-{int(time.time())}.json"
    out.parent.mkdir(parents=True, exist_ok=True)
    cmd = [exe, "record", "--pid", str(args.pid), "--duration", str(args.seconds),
           "--rate", "200", "--format", "speedscope", "-o", str(out)]
    if getattr(args, "nonblocking", False):
        cmd.insert(-2, "--nonblocking")
    try:
        # fail-fast-ok: the literal dict carries timeout= seconds+90
        subprocess.run(cmd, **no_window_kwargs({"check": False, "timeout": args.seconds + 90}))
    except subprocess.TimeoutExpired:
        # py-spy can wedge when the target is saturated: the sample window
        # never finishes but the JSON has already been written. Analyse what
        # exists instead of losing the capture (measured: a 22 s window hit the
        # 112 s ceiling on a busy API and the profile was still usable).
        sys.stderr.write("perf_probe: py-spy overran its window; analysing the capture\n")
    if not out.exists():
        sys.stderr.write("perf_probe: py-spy wrote no profile\n")
        return 1
    return _analyse(out, args.top)


def _analyse(path: Path, top: int) -> int:
    """Aggregate EVERY thread profile - not just ``activeProfileIndex``.

    Reading only the active profile is the mistake this function exists to
    prevent: a 15-thread capture printed 6 samples out of 2 750.
    """
    import collections

    doc = json.loads(path.read_text(encoding="utf-8"))
    frames = doc["shared"]["frames"]

    def label(i: int) -> str:
        f = frames[i]
        name = f.get("name", "?")
        file = (f.get("file") or "").replace("\\", "/").rsplit("/", 1)[-1]
        return f"{name} ({file}:{f.get('line')})" if file else name

    self_c: collections.Counter = collections.Counter()
    incl: collections.Counter = collections.Counter()
    total = 0.0
    for prof in doc.get("profiles", []):
        samples, weights = prof.get("samples") or [], prof.get("weights") or []
        for stack, w in zip(samples, weights):
            if not stack:
                continue
            total += w
            self_c[label(stack[-1])] += w
            for i in set(stack):
                incl[label(i)] += w
    if not total:
        sys.stderr.write("perf_probe: empty profile\n")
        return 1
    print(f"profiles {len(doc.get('profiles', []))}  weight {total:.2f} s  -> {path}")
    print("--- SELF ---")
    for n, c in self_c.most_common(top):
        print(f"{c * 100 / total:6.2f}%  {n[:96]}")
    print("--- INCLUSIVE ---")
    for n, c in incl.most_common(top):
        print(f"{c * 100 / total:6.2f}%  {n[:96]}")
    return 0


def cmd_ab(args) -> int:
    """A,B,B,A on the same payload: two pairs, so a single warm cache cannot lie."""
    order = ["A", "B", "B", "A"]
    results: dict[str, list[tuple[float, float]]] = {"A": [], "B": []}
    cmds = {"A": args.cmd[0], "B": args.cmd[1]}
    # A benchmark command that hangs must not wedge the tool (perf_offenders
    # SPAWN-NO-TIMEOUT); --timeout overrides, 0 means no ceiling.
    _timeout = float(getattr(args, "timeout", 1800.0) or 0) or None
    for which in order:
        cpu0, wall0 = time.process_time(), time.time()
        # shell=True keeps the documented CLI ("--cmd 'node x.mjs'"), and
        # CREATE_NO_WINDOW hides the cmd.exe that shell=True starts - without it
        # that cmd.exe is a console program and therefore a window.
        # timeout as a literal kwarg, not inside the dict: a detector (and a
        # reader) must see the ceiling without evaluating no_window_kwargs
        rc = subprocess.run(cmds[which], shell=True, timeout=_timeout,
                            **no_window_kwargs({})).returncode
        results[which].append(((time.process_time() - cpu0) * 1000, (time.time() - wall0) * 1000))
        print(f"{which} rc={rc} cpu={(results[which][-1][0]):.0f} ms wall={results[which][-1][1]:.0f} ms")
    for which in ("A", "B"):
        cpu = sum(r[0] for r in results[which]) / len(results[which])
        wall = sum(r[1] for r in results[which]) / len(results[which])
        print(f"{which}: cpu {cpu:.0f} ms  wall {wall:.0f} ms (mean of {len(results[which])})")
    return 0


def cmd_report(args) -> int:
    if not LEDGER.exists():
        sys.stderr.write(f"perf_probe: no ledger at {LEDGER}\n")
        return 1
    rows = [json.loads(l) for l in LEDGER.read_text(encoding="utf-8").splitlines() if l.strip()]
    rows = rows[-args.last:]
    if not rows:
        print("(ledger empty)")
        return 0
    print(f"{'ts':20s} {'label':24s} {'sys%':>6s} {'commit':>9s} {'disk ms':>8s}  procs")
    for r in rows:
        procs = ", ".join(f"pid{p['pid']} {p['cpu_pct']}% {p['threads']}t {p['rss_mb']}MB" for p in r["procs"]) or "-"
        print(f"{r['ts']:20s} {r['label'][:24]:24s} {r['sys_cpu_pct']:6.1f} "
              f"{r['commit_mb']:9.0f} {str(r['disk_write_ms']):>8s}  {procs}")
    return 0


def main(argv: list[str]) -> int:
    ap = argparse.ArgumentParser(prog="perf_probe", description=__doc__.split("\n")[0])
    sub = ap.add_subparsers(dest="cmd", required=True)

    s = sub.add_parser("snap", help="append one ledger row")
    s.add_argument("--label", required=True)
    s.add_argument("--pid", type=int, default=0)
    s.set_defaults(fn=cmd_snap)

    s = sub.add_parser("spy", help="py-spy profile, aggregated over all threads")
    s.add_argument("--pid", type=int, default=0, help="default: this repo's API")
    s.add_argument("--seconds", type=int, default=20)
    s.add_argument("--top", type=int, default=15)
    # Default is BLOCKING sampling. Measured 2026-11-05 on the live API: with
    # py-spy's --nonblocking the same 25 s window lost 259 of 1 052 samples
    # (24.6 %) to failed stack walks, and those are exactly the samples taken
    # while memory churns - a silent bias in every percentage this command
    # prints. Blocking lost 0 of 2 024. Opt back in only when the pause is
    # what you are measuring.
    s.add_argument("--nonblocking", action="store_true")
    s.set_defaults(fn=cmd_spy)

    s = sub.add_parser("ab", help="A,B,B,A comparison of two commands")
    s.add_argument("--cmd", action="append", required=True, metavar="SHELL")
    s.add_argument("--timeout", type=float, default=1800.0,
                   help="wall ceiling per run in seconds (0 = no ceiling)")
    s.set_defaults(fn=cmd_ab)

    s = sub.add_parser("report", help="print the ledger")
    s.add_argument("--last", type=int, default=20)
    s.set_defaults(fn=cmd_report)

    args = ap.parse_args(argv)
    if args.cmd == "ab" and len(args.cmd) != 2:
        ap.error("ab needs exactly two --cmd")
    return args.fn(args)


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
