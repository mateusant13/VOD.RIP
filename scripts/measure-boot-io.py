#!/usr/bin/env python
"""scripts/measure-boot-io.py - the boot/settle I/O verdict for the running API.

WHY THIS EXISTS (retro 2026-11-26): the first version of this measurement resolved
the API pid by matching a `py ... run.py` command line, which on Windows is the
LAUNCHER, not the server. The launcher performs no I/O, so the arm read 0 ops/s
and reported a victory that could not fail - a false green that a later
`netstat` reading contradicted (972 574 ops/s on the same boot). The subject is
therefore resolved the way the platform reports it - the pid LISTENING on the
port - and a run that cannot name that pid REFUSES with exit 3 instead of
printing a number.

VERDICT is the owner's line (verbatim: "im talking about the 61k that should be
20k or something"): a SETTLED window of 10 s must stay under 20 000 ops/s. The
boot window is printed for context and is NOT a gate - a fresh boot legitimately
warms caches, and the watcher's actuator only acts on a sustained >=10 s span.

  py -3 scripts/measure-boot-io.py [--port 7897] [--settle-after 60]

Exit 0 = settled window under the line; 2 = over the line; 3 = could not measure
(no listener, or the listener vanished during the window). Each run prints the
pid, the uptime, both windows, and the verdict, so the number always carries the
process it describes.
"""
from __future__ import annotations

import sys as _sys
from pathlib import Path as _Path
_sys.path.insert(0, str(_Path(__file__).resolve().parent / 'lib'))
from hidden_exec import no_window_kwargs  # noqa: E402

import argparse
import subprocess
import sys
import time

try:
    import psutil
except ImportError:  # pragma: no cover - psutil ships with the backend env
    print("CANNOT-MEASURE: psutil missing (pip install psutil)", flush=True)
    sys.exit(3)

LINE_OPS_PER_S = 20_000.0


def listener_pid(port: int) -> int | None:
    """The pid LISTENING on `port`, from the OS table - never a cmdline match."""
    out = subprocess.run(
        ["netstat", "-ano"], capture_output=True, text=True, errors="replace",
        timeout=60,
     **no_window_kwargs({}), ).stdout
    for line in out.splitlines():
        parts = line.split()
        if len(parts) < 5 or parts[0] != "TCP" or parts[3] != "LISTENING":
            continue
        if parts[1].endswith(f":{port}") and parts[-1].isdigit():
            return int(parts[-1])
    return None


def window(proc: "psutil.Process", seconds: float) -> dict:
    a, c0 = proc.io_counters(), proc.cpu_times()
    t0 = time.time()
    time.sleep(seconds)
    b, c1 = proc.io_counters(), proc.cpu_times()
    dt = time.time() - t0
    ops = (b.read_count - a.read_count) + (b.write_count - a.write_count)
    byt = (b.read_bytes - a.read_bytes) + (b.write_bytes - a.write_bytes)
    cpu = (c1.user - c0.user) + (c1.system - c0.system)
    return {
        "dt": dt,
        "ops": ops,
        "ops_per_s": ops / dt if dt else 0.0,
        "bytes": byt,
        "bytes_per_op": byt / ops if ops else 0.0,
        "cores": cpu / dt if dt else 0.0,
    }


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--port", type=int, default=7897)
    ap.add_argument("--boot-window", type=float, default=3.0)
    ap.add_argument("--settle-after", type=float, default=60.0,
                    help="seconds of uptime to wait before the settled window")
    ap.add_argument("--settle-window", type=float, default=10.0)
    args = ap.parse_args()

    pid = listener_pid(args.port)
    if pid is None:
        print(f"CANNOT-MEASURE: nothing LISTENING on :{args.port}", flush=True)
        return 3
    try:
        proc = psutil.Process(pid)
        uptime = time.time() - proc.create_time()
    except psutil.Error as exc:
        print(f"CANNOT-MEASURE: pid {pid} unreadable ({exc})", flush=True)
        return 3
    print(f"pid {pid}  uptime {uptime:.0f}s  port {args.port}", flush=True)

    boot = window(proc, args.boot_window)
    print(
        f"BOOT   {boot['dt']:.1f}s ops={boot['ops']} ({boot['ops_per_s']:.0f}/s) "
        f"{boot['bytes_per_op']:.0f} B/op {boot['cores']:.2f} cores  [context, not a gate]",
        flush=True,
    )

    wait = args.settle_after - (time.time() - proc.create_time())
    if wait > 0:
        print(f"waiting {wait:.0f}s for the boot waves to drain", flush=True)
        time.sleep(wait)

    settle = window(proc, args.settle_window)
    verdict_ok = settle["ops_per_s"] < LINE_OPS_PER_S
    print(
        f"SETTLE {settle['dt']:.1f}s ops={settle['ops']} ({settle['ops_per_s']:.0f}/s) "
        f"{settle['bytes_per_op']:.0f} B/op {settle['cores']:.2f} cores",
        flush=True,
    )
    print(
        f"VERDICT {'UNDER' if verdict_ok else 'OVER'} the {LINE_OPS_PER_S:.0f} ops/s line"
        f"  (pid {pid}, uptime {time.time() - proc.create_time():.0f}s)",
        flush=True,
    )
    if not proc.is_running():
        print("CANNOT-MEASURE: the listener vanished during the window", flush=True)
        return 3
    return 0 if verdict_ok else 2


if __name__ == "__main__":
    sys.exit(main())
