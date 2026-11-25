#!/usr/bin/env python3
"""Metric gate: replay the project's metric journeys and refuse on any ceiling breach.

The correctness suite (`scripts/suite-gate.py`) proves the product answers; this gate
proves it answers *within the budget a user tolerates*. It reuses the `metric-load-audit`
skill's driver (one instrument, no second probe) and the project's own journey file.

    py -3 scripts/metric-gate.py --base-url http://127.0.0.1:8012
    py -3 scripts/metric-gate.py --base-url http://127.0.0.1:8012 --ramp 1,10,40

Exit codes: 0 every row passes; 2 a ceiling was breached (message names the row, the
measured value and the ceiling); 3 cannot measure — the driver is missing, the server
refused, or the box was too busy to attribute a latency, which is never a pass.

A latency row measured on a box that another project is already using describes the
queue, not the product: MEASURED 2026-11-25, the same server read `search` p95 1 041 ms
at 55 % ambient CPU and 3 642 ms at 77 %. So the gate samples the box load before it
starts and refuses above `--max-load` CPU percent unless you say `--allow-load`.

The verdict is printed before the exit code exists, because a refusal that only reaches
a redirected file teaches the next reader to ignore it.
"""
from __future__ import annotations

import argparse
import csv
import os
import subprocess
import sys
import urllib.error
import urllib.request
from pathlib import Path

HERE = Path(__file__).resolve().parent
DEFAULT_DRIVER = Path(
    os.environ.get("METRIC_LOAD_DRIVER", "")
    or r"C:/Users/Administrador/.agents/skills/_packs/performance/metric-load-audit/scripts/load_driver.py"
)


def reachable(base_url: str) -> bool:
    try:
        urllib.request.urlopen(base_url.rstrip("/") + "/api/health", timeout=10).read()
        return True
    except (urllib.error.URLError, OSError):
        return False


def box_load() -> float:
    """CPU percent over a 1 s window; 0.0 when psutil is unavailable.

    A missing reading must not block the gate (psutil ships with the backend, but
    this gate is also run from a bare shell), so the failure mode is "measure and
    report", not "refuse for the wrong reason".
    """
    try:
        import psutil
    except ImportError:
        return 0.0
    return float(psutil.cpu_percent(interval=1.0))


def _journey_rows(journeys: Path) -> list[dict[str, str]]:
    """Plain tab split, matching the driver's reader (no csv quoting of predicates)."""
    lines = [ln for ln in journeys.read_text(encoding="utf-8").splitlines() if ln.strip()]
    if not lines:
        return []
    header = [c.strip() for c in lines[0].split("\t")]
    return [dict(zip(header, [c.strip() for c in ln.split("\t")])) for ln in lines[1:]]


def byte_ceilings(journeys: Path) -> dict[str, int]:
    """step id -> max_bytes, when the journey file declares one."""
    out: dict[str, int] = {}
    if not journeys.is_file():
        return out
    lines = [ln for ln in journeys.read_text(encoding="utf-8").splitlines() if ln.strip()]
    if not lines:
        return out
    header = [c.strip() for c in lines[0].split("\t")]
    if "max_bytes" not in header:
        return out
    idx = header.index("max_bytes")
    for line in lines[1:]:
        cells = [c.strip() for c in line.split("\t")]
        if len(cells) <= idx or not cells[idx]:
            continue
        out[f"{cells[0]}.{cells[1]}"] = int(cells[idx])
    return out


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--base-url", required=True)
    ap.add_argument("--driver", default=str(DEFAULT_DRIVER))
    ap.add_argument("--journeys", default=str(HERE / "metric-journeys.tsv"))
    ap.add_argument("--ramp", default="1", help="user levels, e.g. 1 or 1,10,40")
    ap.add_argument("--level-seconds", type=int, default=240,
                    help="seconds per user level; must be long enough for one user to walk every journey "
                         "AND to give every row --min-samples samples, or the gate refuses with "
                         "CANNOT-MEASURE instead of passing on missing rows. Measured 2026-11-25: 60 s "
                         "yields ~7 samples per row, where p95 IS the maximum (settings p95 1 028 ms at "
                         "n=8 vs 311 ms at n=27 on the same server). Smoke mode: --level-seconds 60 "
                         "--min-samples 5.")
    ap.add_argument("--think", type=float, default=1.0)
    ap.add_argument("--min-samples", type=int, default=20,
                    help="per-row sample floor; a p95 over fewer samples is a coin toss, not a budget "
                         "(20 is the smallest n where p95 is a percentile rather than the max)")
    ap.add_argument("--out", default=str(HERE.parent / "runs" / "metric-scorecard.tsv"))
    ap.add_argument("--max-load", type=float, default=25.0,
                    help="refuse when the box's CPU is above this percent before the run (default 25): "
                         "a latency measured while another project owns the machine describes its "
                         "queue, not this product")
    ap.add_argument("--allow-load", action="store_true",
                    help="measure anyway on a busy box; the printed load is then part of the claim")
    args = ap.parse_args(argv)

    driver, journeys, out = Path(args.driver), Path(args.journeys), Path(args.out)
    if not driver.is_file():
        print(f"metric-gate: REFUSED — driver not found at {driver} (set METRIC_LOAD_DRIVER)", flush=True)
        return 3
    if not reachable(args.base_url):
        print(f"metric-gate: CANNOT-MEASURE — no server at {args.base_url}; a refused connection is not a pass", flush=True)
        return 3
    load = box_load()
    if load > args.max_load and not args.allow_load:
        print(f"metric-gate: CANNOT-MEASURE — the box is at {load:.0f}% CPU (limit "
              f"{args.max_load:.0f}%); a latency row read now describes the queue, not the "
              f"product. Wait for a quiet window, or pass --allow-load to measure anyway "
              f"and carry the load in the claim.", flush=True)
        return 3

    out.parent.mkdir(parents=True, exist_ok=True)
    cmd = [sys.executable, str(driver), "--base-url", args.base_url, "--journeys", str(journeys),
           "--ramp", args.ramp, "--level-seconds", str(args.level_seconds), "--think", str(args.think),
           "--out", str(out)]
    print("metric-gate: measuring " + " ".join(cmd[1:]), flush=True)
    # The driver's own window is level_seconds per level; the deadline is that
    # plus a fixed allowance, so a wedged driver refuses BY NAME instead of
    # leaving the gate hanging until an outer clock kills it (the gate is the
    # decider, so it must print its own verdict).
    levels = len([x for x in args.ramp.split(",") if x.strip()])
    deadline = args.level_seconds * max(1, levels) + 120
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=deadline)
    except subprocess.TimeoutExpired:
        print(f"metric-gate: CANNOT-MEASURE — driver exceeded {deadline}s "
              f"({levels} level(s) x {args.level_seconds}s + 120s); no scorecard verdict", flush=True)
        return 3
    tail = (proc.stdout + proc.stderr).strip().splitlines()[-3:]
    for line in tail:
        print("  " + line, flush=True)

    if not out.is_file():
        print("metric-gate: CANNOT-MEASURE — driver produced no scorecard", flush=True)
        return 3

    caps = byte_ceilings(journeys)
    rows = list(csv.DictReader(out.open(encoding="utf-8"), delimiter="\t"))
    declared = {f"{r['journey']}.{r['step']}" for r in _journey_rows(journeys)}
    seen = {row["id"].split("@")[0].removeprefix("journey.") for row in rows}
    missing = sorted(declared - seen)
    if missing:
        # A step that produced no sample is not a pass: the row would disappear from
        # the table and the gate would go green on less evidence than it declared.
        print(f"metric-gate: CANNOT-MEASURE — {len(missing)} declared step(s) produced no row: "
              + ", ".join(missing) + f"; raise --level-seconds (now {args.level_seconds})", flush=True)
        return 3
    breaches: list[str] = []
    thin = [r["id"] for r in rows if int(r["n"] or 0) < args.min_samples]
    if thin:
        # p95 over two samples is the max, so a thin row flips green/red run to run
        # and the gate becomes a coin toss instead of a budget check.
        print(f"metric-gate: CANNOT-MEASURE — {len(thin)} row(s) under {args.min_samples} samples: "
              + ", ".join(thin) + "; raise --level-seconds or lower --think", flush=True)
        return 3
    for row in rows:
        rid, verdict = row["id"], row["verdict"]
        if verdict in ("OVER", "FAIL"):
            breaches.append(f"{rid} {verdict}: p95 {row['p95']} ms > ceiling {float(row['ceiling']) * 1000:.0f} ms"
                            + ("" if row["correctness"] != "FAIL" else " (correctness FAIL)"))
        key = rid.split("@")[0].removeprefix("journey.")
        cap = caps.get(key)
        if cap is not None and int(row["out_b"] or 0) > cap:
            breaches.append(f"{rid} OVER size: {int(row['out_b'])} B > {cap} B")

    print(f"metric-gate: {len(rows)} rows, {len(breaches)} breach(es) — scorecard {out}", flush=True)
    for b in breaches:
        print("  BREACH " + b, flush=True)
    if breaches:
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
