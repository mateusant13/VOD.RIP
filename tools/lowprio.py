"""Run a benchmark so it can NEVER make the desktop lag.

The rule this tool enforces: a measurement may cost wall-clock time, but it may
not cost the owner a usable machine. Three independent brakes, all applied to
the child AND every process it spawns:

  1. IDLE priority class (Windows) / nice +19 (POSIX). The scheduler hands the
     CPU to anything the owner touches first.
  2. Affinity pinned to the N least-busy cores (default 2 of however many the
     box has), so a thread-pool explosion cannot spread over every core.
  3. A governor: when the machine's own idle time drops below a floor for a
     few seconds, the child tree is SUSPENDED until the desktop breathes again.
  4. A DISK budget: the run refuses to start when the drive it writes to is
     nearly full, and is suspended/killed if it eats past the watch floor. A
     benchmark that fills the system drive is not a benchmark, it is damage.

Thread-pool env caps are set too (OMP/MKL/NUMEXPR/TOKENIZERS), because most
benchmark lag is one library defaulting to `nproc` workers.

Timings produced under this runner are NOT valid latency evidence — they are
throttled on purpose. Use it for throughput/correctness runs, and take the
latency numbers with the machine quiet.

Usage:
    py -3 tools/lowprio.py --cores 2 -- python bench_embedding.py --limit 500
    py -3 tools/lowprio.py --cores 4 --min-free-cpu 35 -- node bench.mjs
"""
from __future__ import annotations

import argparse
import os
import shutil
import sys
import tempfile
import time

import psutil

# Every child process goes through the one hidden launcher: a console program
# started from a host with no console (agent service, scheduled task) gets a
# visible console window. See scripts/lib/hidden_exec.py.
sys.path.insert(0, str(os.path.join(os.path.dirname(os.path.abspath(__file__)), os.pardir, "scripts", "lib")))
from hidden_exec import no_window_kwargs  # noqa: E402


def pick_cores(count: int) -> list[int]:
    """The `count` cores that were least busy over a short sample."""
    psutil.cpu_percent(percpu=True)  # prime
    time.sleep(0.4)
    load = psutil.cpu_percent(percpu=True)
    order = sorted(range(len(load)), key=lambda i: load[i])
    return sorted(order[:count])


def apply_limits(proc: psutil.Process, cores: list[int], idle: bool) -> None:
    for p in [proc, *proc.children(recursive=True)]:
        try:
            p.cpu_affinity(cores)
        except (psutil.Error, AttributeError, ValueError):
            pass
        try:
            if hasattr(psutil, "IDLE_PRIORITY_CLASS") and idle:
                p.nice(psutil.IDLE_PRIORITY_CLASS)
            elif hasattr(psutil, "BELOW_NORMAL_PRIORITY_CLASS") and not idle:
                p.nice(psutil.BELOW_NORMAL_PRIORITY_CLASS)
            else:
                p.nice(19)
        except (psutil.Error, AttributeError, ValueError):
            pass


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--cores", type=int, default=2, help="cores to pin to (default 2)")
    ap.add_argument(
        "--min-free-cpu",
        type=float,
        default=45.0,
        help="system idle %% that must stay available; below it the child is paused (default 45)",
    )
    ap.add_argument("--no-idle-class", action="store_true", help="use BELOW_NORMAL instead of IDLE")
    ap.add_argument(
        "--min-free-gb",
        type=float,
        default=20.0,
        help="refuse to start below this much free space on the target drive (default 20)",
    )
    ap.add_argument(
        "--watch-gb",
        type=float,
        default=12.0,
        help="pause the child when free space drops below this (default 12)",
    )
    ap.add_argument("command", nargs=argparse.REMAINDER, help="-- <command> [args...]")
    args = ap.parse_args(argv)

    cmd = args.command[1:] if args.command and args.command[0] == "--" else args.command
    if not cmd:
        ap.error("no command given (use: -- <command> [args...])")

    cores = pick_cores(max(1, min(args.cores, psutil.cpu_count(logical=True) or 1)))
    # Where the work will write: the cwd's drive plus the temp drive (models,
    # caches and scratch files default there even when the cwd looks roomy).
    drives = {}
    for target in {os.getcwd(), tempfile.gettempdir()}:
        drive = os.path.splitdrive(os.path.abspath(target))[0] or os.path.abspath(target)[:1]
        try:
            drives[drive] = shutil.disk_usage(target)
        except OSError:
            pass
    for drive, usage in drives.items():
        free_gb = usage.free / 1e9
        print(f"[lowprio] disk {drive} free {free_gb:.1f} GB", flush=True)
        if free_gb < args.min_free_gb:
            print(
                f"[lowprio] REFUSING: {drive} has {free_gb:.1f} GB free, below the "
                f"--min-free-gb {args.min_free_gb:.0f} GB floor. Clean up first.",
                file=sys.stderr,
            )
            return 2

    env = os.environ.copy()
    env.update(
        {
            "OMP_NUM_THREADS": str(len(cores)),
            "MKL_NUM_THREADS": str(len(cores)),
            "NUMEXPR_NUM_THREADS": str(len(cores)),
            "OPENBLAS_NUM_THREADS": str(len(cores)),
            "VECLIB_MAXIMUM_THREADS": str(len(cores)),
            "TOKENIZERS_PARALLELISM": "false",
            "HF_HUB_DISABLE_TELEMETRY": "1",
        }
    )
    print(
        f"[lowprio] cores={cores} idle_class={not args.no_idle_class} "
        f"min_free_cpu={args.min_free_cpu}% -> {' '.join(cmd)}",
        flush=True,
    )

    started = time.time()
    proc = psutil.Popen(cmd, **no_window_kwargs({"env": env}))
    apply_limits(proc, cores, idle=not args.no_idle_class)

    suspended = False
    low_since = None
    try:
        # fail-fast-ok: the monitor ends when the child exits; SIGINT restores its limits
        while True:
            if not proc.is_running() or proc.status() == psutil.STATUS_ZOMBIE:
                break
            idle = 100.0 - psutil.cpu_percent(interval=1.0)
            try:
                apply_limits(proc, cores, idle=not args.no_idle_class)
            except psutil.Error:
                break  # child (or its tree) already gone
            starved_disk = [
                (d, shutil.disk_usage(d if d else ".").free / 1e9)
                for d in drives
                if shutil.disk_usage(d if d else ".").free / 1e9 < args.watch_gb
            ]
            if starved_disk:
                detail = ", ".join(f"{d} {free:.1f} GB" for d, free in starved_disk)
                try:
                    proc.suspend()
                    suspended = True
                except psutil.Error:
                    pass
                print(f"[lowprio] DISK FLOOR hit ({detail}) — child paused; free space or stop it", flush=True)
                break
            if idle < args.min_free_cpu:
                low_since = low_since or time.time()
                if not suspended and time.time() - low_since > 3:
                    try:
                        proc.suspend()
                        suspended = True
                        print(f"[lowprio] desktop starving (idle {idle:.0f}%) — child paused", flush=True)
                    except psutil.Error:
                        break  # child already gone
            else:
                low_since = None
                if suspended:
                    try:
                        proc.resume()
                        print("[lowprio] desktop recovered — child resumed", flush=True)
                    except psutil.Error:
                        break
                    suspended = False
            time.sleep(0.5)
    except KeyboardInterrupt:
        if suspended:
            proc.resume()
        proc.terminate()
        raise

    # One day is the wrapper's ceiling: a job that outlives it is wedged.
    rc = proc.wait(timeout=24 * 3600)
    try:
        cpu = sum(t.user + t.system for t in [proc.cpu_times()])
    except psutil.Error:
        cpu = 0.0
    wall = time.time() - started
    print(f"[lowprio] exit={rc} wall={wall:.1f}s child_cpu={cpu:.1f}s up_to_{len(cores)}_cores", flush=True)
    return rc


if __name__ == "__main__":
    raise SystemExit(main())
