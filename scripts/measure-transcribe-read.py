"""Attribute a transcribe child's disk reads to a pid and a phase.

WHY: the watcher's relief actuator measured `python.exe` = backend/worker_server.py
at ~11.7 MB/s READ and 45 ms per disk op while a transcription pass ran, and the
pace of the audio fetch (capacity_budget.background_fetch_pace() ~ 29.5x, i.e.
~243 KB/s of a ~8.25 KB/s stream) cannot produce that by construction. This probe
answers the question the arithmetic could not: WHICH pid and WHICH phase.

It LAUNCHES the child itself (`-- <argv>`), so the tree root is Popen.pid and the
numbers are the child's own -- no cmdline search, no confusion with the launcher.
Per sample (default 500 ms) it records, for every pid in the tree:

  * read_bytes / write_bytes deltas   (psutil.Process.io_counters, per pid)
  * cpu_times user+system deltas

and for every physical disk: read_bytes/write_bytes/read_count/write_count and
read_time/write_time deltas -- read_time/read_count is the milliseconds per disk
op the stutter was reported in. Sample interval is a floor on any phase, exactly
as spawn-census.py: a process/op shorter than one sample is invisible.

Phases come from the child's OWN log lines (a reader thread timestamps every
line of stdout), never from a guessed clock: the table shows what the tree read
BETWEEN two log lines.

Usage (never without a ceiling):

    PYTHONPATH=I:/!watcher py -3 -m watcher run --cpu 30 -- \
        py -3 scripts/measure-transcribe-read.py --seconds 900 --json runs/x.json -- \
        py -3 -m services.archive_transcribe --once --poll-interval 2

Exit code is the child's, so a wrapper can gate on it.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import threading
import time
from pathlib import Path

import psutil

sys.path.insert(0, str(Path(__file__).resolve().parent))
from lib import hidden_exec as _hidden  # noqa: E402

BACKEND = Path(__file__).resolve().parent.parent / "backend"

# A log line -> phase name. The FIRST match wins; order matters ('loaded in'
# before 'loaded'). Keep these anchored to real lines in archive_transcribe.py.
# (pattern, phase, kind). kind='end' means the SEGMENT THAT ENDS at this line
# is that phase: "Parakeet recognizer loaded in 34.2s" reports the load AFTER
# it finished, so labelling forward would charge 416 MB of weights to the
# previous phase. Everything else starts a segment.
PHASE_LINES: list[tuple[re.Pattern, str, str]] = [
    (re.compile(r"Parakeet recognizer loaded in"), "model-load", "end"),
    (re.compile(r"archive transcribe worker: plan="), "pool-planned", "start"),
    (re.compile(r"transcribe .*/.*: (start|fetch|audio)", re.I), "job-start", "start"),
    (re.compile(r"claim|spawn", re.I), "claim", "start"),
    (re.compile(r"fetch|download", re.I), "fetch", "start"),
    (re.compile(r"commit|manifest|checkpoint|rows", re.I), "write", "start"),
    (re.compile(r"transcrib|chunk", re.I), "decode", "start"),
]


def _phase_for(line: str) -> tuple[str, str] | None:
    for pat, name, kind in PHASE_LINES:
        if pat.search(line):
            return name, kind
    return None


def _tree(root: psutil.Process) -> list[psutil.Process]:
    out = [root]
    try:
        out.extend(root.children(recursive=True))
    except (psutil.NoSuchProcess, psutil.AccessDenied):
        pass
    return out


def _io(p: psutil.Process) -> tuple[int, int, float]:
    """(read_bytes, write_bytes, cpu_seconds) or zeros when the pid is gone."""
    try:
        io = p.io_counters()
        ct = p.cpu_times()
        return io.read_bytes, io.write_bytes, ct.user + ct.system
    except (psutil.NoSuchProcess, psutil.AccessDenied, OSError):
        return 0, 0, 0.0


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--seconds", type=float, default=900.0, help="hard wall limit")
    ap.add_argument("--interval", type=float, default=0.5, help="sample seconds")
    ap.add_argument("--json", default="", help="write the full samples here")
    ap.add_argument("--label", default="", help="free-text label for the receipt")
    ap.add_argument("--latency-dir", default="",
                    help="probe a 4 KiB read+write op here every 200 ms (the "
                         "interactive floor: another process's disk op must stay "
                         "under ~10 ms while the pass runs)")
    ap.add_argument("cmd", nargs=argparse.REMAINDER)
    args = ap.parse_args()
    cmd = [c for c in args.cmd if c != "--"]
    if cmd and cmd[0] == "--":
        cmd = cmd[1:]
    if not cmd:
        ap.error("a child argv is required after --")

    env = dict(os.environ)
    # Hidden through the repo's own helper, not by hand: _hidden.popen applies
    # the flags AND registers the child in the kill-on-close job. A bare Popen
    # here was flagged by tests/test_no_console_children.py, and it was right --
    # a probe that paints a console while it measures is the defect it measures.
    child = _hidden.popen(
        cmd, cwd=str(BACKEND), env=env,
        stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
        text=True, encoding="utf-8", errors="replace", bufsize=1,
    )
    t0 = time.monotonic()
    root = psutil.Process(child.pid)
    lines: list[str] = []
    samples: list[dict] = []
    seg_start = [0]
    phase = "boot"
    phase_start = 0.0

    def _pump() -> None:
        nonlocal phase, phase_start
        assert child.stdout is not None
        for line in child.stdout:
            line = line.rstrip("\n")
            lines.append(line)
            t = time.monotonic() - t0
            hit = _phase_for(line)
            if hit:
                new, kind = hit
                if kind == "end":
                    # Retro-label the segment this line CLOSES.
                    end = len(samples)
                    for i in range(seg_start[0], end):
                        samples[i]["phase"] = new
                    print(f"[{t:7.2f}s] PHASE segment [{phase_start:.2f}s..{t:.2f}s] "
                          f"= {new}", flush=True)
                    phase, phase_start = f"after-{new}", t
                    seg_start[0] = end
                elif new != phase:
                    print(f"[{t:7.2f}s] PHASE {phase} -> {new}",
                          f"({t - phase_start:.2f}s)", flush=True)
                    phase, phase_start = new, t
                    seg_start[0] = len(samples)
            print(f"[{t:7.2f}s] {line[:200]}", flush=True)

    threading.Thread(target=_pump, daemon=True).start()

    # Interactive floor: a COMPETING process doing one 4 KiB write+read op, the
    # unit the stutter was reported in. Runs on its own thread so its latency is
    # not the sampler's own scheduling.
    lat_samples: list[tuple[float, float]] = []
    stop_lat = threading.Event()

    def _latency_probe(d: str) -> None:
        f = Path(d) / "tc-latency-probe.bin"
        blob = b"x" * 4096
        while not stop_lat.is_set():
            t0i = time.monotonic()
            try:
                with open(f, "wb") as fh:
                    fh.write(blob)
                    fh.flush()
                    os.fsync(fh.fileno())
                with open(f, "rb") as fh:
                    fh.read()
            except OSError:
                pass
            lat_samples.append((time.monotonic() - t0i, t0i - t0))
            stop_lat.wait(0.2)
        try:
            f.unlink()
        except OSError:
            pass

    if args.latency_dir:
        threading.Thread(target=_latency_probe, args=(args.latency_dir,),
                         daemon=True, name="lat-probe").start()

    prev: dict[int, tuple[int, int, float]] = {}
    prev_disk = psutil.disk_io_counters(perdisk=True)
    prev_t = time.monotonic()
    ncpu = psutil.cpu_count(logical=True) or 1
    peak_read_mbs = 0.0
    peak_op_ms = 0.0

    print(f"probe: child pid {child.pid} label={args.label!r} interval={args.interval}s",
          flush=True)
    while True:
        time.sleep(args.interval)
        now = time.monotonic()
        if now - t0 > args.seconds:
            print(f"probe: {args.seconds:.0f}s wall limit hit — stopping the child",
                  flush=True)
            child.terminate()
            try:
                child.wait(timeout=10)
            except subprocess.TimeoutExpired:
                child.kill()
            break
        dt = now - prev_t
        prev_t = now
        procs = _tree(root)
        names = {}
        row = {"t": round(now - t0, 3), "phase": phase, "read_mbs": 0.0,
               "write_mbs": 0.0, "cpu_pct": 0.0, "procs": {}}
        cur: dict[int, tuple[int, int, float]] = {}
        for p in procs:
            rb, wb, cs = _io(p)
            if p.pid not in prev:
                prev[p.pid] = (0, 0, 0.0)  # count the process, not its pre-fork parent
            prb, pwb, pcs = prev[p.pid]
            read = max(0, rb - prb) / dt
            write = max(0, wb - pwb) / dt
            cpu = max(0.0, (cs - pcs) / dt)  # pid reuse can invert the delta
            cur[p.pid] = (rb, wb, cs)
            if read or write or cpu:
                try:
                    name = p.name()
                except psutil.Error:
                    name = "?"
                names[p.pid] = name
                row["procs"][str(p.pid)] = {
                    "name": name, "read_mbs": round(read / 1e6, 3),
                    "write_mbs": round(write / 1e6, 3),
                    "cpu_pct": round(cpu * 100, 1),
                }
            row["read_mbs"] += read / 1e6
            row["write_mbs"] += write / 1e6
            row["cpu_pct"] += cpu * 100 / ncpu
        prev = cur
        # disks: read_time/read_count of the delta is ms per op, the unit the
        # stutter was reported in.
        dcur = psutil.disk_io_counters(perdisk=True)
        for dev, c in dcur.items():
            d0 = prev_disk.get(dev)
            if d0 is None:
                continue
            dr = c.read_count - d0.read_count
            dw = c.write_count - d0.write_count
            ms = 0.0
            if dr:
                ms = max(ms, (c.read_time - d0.read_time) / dr)
            if dw:
                ms = max(ms, (c.write_time - d0.write_time) / dw)
            row.setdefault("disks", {})[dev] = {
                "read_mbs": round((c.read_bytes - d0.read_bytes) / dt / 1e6, 3),
                "write_mbs": round((c.write_bytes - d0.write_bytes) / dt / 1e6, 3),
                "ops_s": round((dr + dw) / dt, 1),
                "ms_op": round(ms, 2),
            }
            if dev.startswith("PhysicalDrive"):
                peak_op_ms = max(peak_op_ms, ms) if (dr + dw) else peak_op_ms
        prev_disk = dcur
        peak_read_mbs = max(peak_read_mbs, row["read_mbs"])
        samples.append(row)
        top = sorted(row["procs"].items(), key=lambda kv: -kv[1]["read_mbs"])[:2]
        top_s = " ".join(f"{pid}:{v['name']}/{v['read_mbs']:.2f}MB/s" for pid, v in top)
        print(f"t={row['t']:6.2f} {row['phase']:<10} r={row['read_mbs']:7.2f}MB/s "
              f"w={row['write_mbs']:7.2f}MB/s cpu={row['cpu_pct']:5.1f}% {top_s}",
              flush=True)
        if child.poll() is not None:
            # Drain a last sample after exit is unnecessary; the child is gone.
            break

    rc = child.wait(timeout=30)
    elapsed = time.monotonic() - t0
    stop_lat.set()

    # --- phase summary: read bytes attributed per phase and per pid ----------
    phase_read: dict[str, float] = {}
    phase_secs: dict[str, float] = {}
    pid_read: dict[str, float] = {}
    pid_name: dict[str, str] = {}
    for row in samples:
        ph = row["phase"]
        phase_read[ph] = phase_read.get(ph, 0.0) + row["read_mbs"]
        phase_secs[ph] = phase_secs.get(ph, 0.0) + args.interval
        for pid, v in row["procs"].items():
            pid_read[pid] = pid_read.get(pid, 0.0) + v["read_mbs"] * args.interval
            pid_name[pid] = v["name"]
    tree_read = sum(pid_read.values())
    print("\n=== READ ATTRIBUTION ===", flush=True)
    print(f"child rc={rc} elapsed={elapsed:.1f}s samples={len(samples)} "
          f"peak_read={peak_read_mbs:.2f}MB/s peak_disk_op={peak_op_ms:.1f}ms", flush=True)
    for ph in sorted(phase_read, key=lambda k: -phase_read[k]):
        print(f"{ph:<12} {phase_secs[ph]:7.1f}s  {phase_read[ph]:9.1f} MB read", flush=True)
    for pid in sorted(pid_read, key=lambda k: -pid_read[k])[:8]:
        print(f"pid {pid:<7} {pid_name.get(pid, '?'):<24} {pid_read[pid]:9.1f} MB read",
              flush=True)
    print(f"TREE TOTAL READ: {tree_read:.1f} MB over {elapsed:.1f}s "
          f"= {tree_read / elapsed:.2f} MB/s mean", flush=True)
    lat_stats = {}
    if lat_samples:
        vals = sorted(x for x, _ in lat_samples)
        def _p(q: float) -> float:
            return vals[min(len(vals) - 1, int(q * len(vals)))] * 1000.0
        lat_stats = {"n": len(vals), "p50_ms": round(_p(0.50), 2),
                     "p95_ms": round(_p(0.95), 2), "max_ms": round(vals[-1] * 1000, 2)}
        print(f"INTERACTIVE FLOOR (4 KiB write+fsync+read, competing process): "
              f"n={lat_stats['n']} p50={lat_stats['p50_ms']}ms "
              f"p95={lat_stats['p95_ms']}ms max={lat_stats['max_ms']}ms", flush=True)

    if args.json:
        out = Path(args.json)
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(json.dumps({
            "label": args.label, "cmd": cmd, "rc": rc, "elapsed_s": round(elapsed, 1),
            "peak_read_mbs": round(peak_read_mbs, 2),
            "peak_disk_op_ms": round(peak_op_ms, 2),
            "tree_total_read_mb": round(tree_read, 1),
            "pid_read_mb": {pid: round(v, 1) for pid, v in pid_read.items()},
            "pid_names": pid_name,
            "phase_read_mb": {k: round(v, 1) for k, v in phase_read.items()},
            "phase_secs": {k: round(v, 1) for k, v in phase_secs.items()},
            "latency": lat_stats,
            "latency_series": [[round(a, 4), round(b, 2)] for a, b in lat_samples],
            "samples": samples,
        }, indent=1), encoding="utf-8")
        print(f"json: {out}", flush=True)
    return rc


if __name__ == "__main__":
    sys.exit(main())
