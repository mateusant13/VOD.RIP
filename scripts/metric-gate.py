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

import sys as _sys
from pathlib import Path as _Path
_sys.path.insert(0, str(_Path(__file__).resolve().parent / 'lib'))
from hidden_exec import no_window_kwargs  # noqa: E402

import argparse
import csv
import os
import subprocess
import sys
import tempfile
import urllib.error
import urllib.request
from pathlib import Path

HERE = Path(__file__).resolve().parent
# The driver lives in THIS repo (scripts/metric-load-driver.py, same CLI) and the
# skill-pack copy is the fallback, not the other way round: measured 2026-11-27,
# the pack path does not exist on this box, so every metric run refused with
# "driver not found" and the budget rail answered CANNOT-MEASURE for weeks while
# the instrument it needed sat in the tree.
_DRIVER_CANDIDATES = (HERE / "metric-load-driver.py",)
# The skill-pack fallback that used to sit beside the in-repo driver was a
# RETIRED path (`C:/Users/Administrador/.agents/skills/_packs/performance/
# metric-load-audit/scripts/load_driver.py`) that exists on no box after the
# skills unification, and the "canonical" replacement does not exist either.
# A dead second candidate cannot make a run work; it only moves the refusal one
# layer down, so the in-repo driver is the default and
# `METRIC_LOAD_DRIVER` is the explicit override.
DEFAULT_DRIVER = Path(
    os.environ.get("METRIC_LOAD_DRIVER") or (HERE / "metric-load-driver.py")
)


def reachable(base_url: str) -> bool:
    try:
        urllib.request.urlopen(base_url.rstrip("/") + "/api/health", timeout=10).read()
        return True
    except (urllib.error.URLError, OSError):
        return False


def box_load() -> float | None:
    """CPU percent over a 1 s window; **None** when the reading is unavailable.

    MEASURED 2026-11-27: this returned 0.0 on a missing psutil, and 0.0 is a
    CLAIM -- "the box is idle" -- not a missing one. The gate then printed
    "box load 0% CPU (limit 25%)" and greened a latency claim it never
    qualified. A reading that cannot be taken is reported as unknown and the
    caller decides; it is never substituted with the most convenient number.
    """
    try:
        import psutil
    except ImportError:
        return None
    try:
        return float(psutil.cpu_percent(interval=1.0))
    except (OSError, RuntimeError, AttributeError, ValueError):
        # Narrow on purpose: these are the ways a psutil counter fails on this
        # platform. Anything else is a bug in the probe and must crash loudly
        # rather than be reported as "no reading".
        return None


def _tsv_parts(journeys: Path) -> tuple[list[str], list[str]]:
    """Header and data lines, split exactly like the driver reads them."""
    lines = [ln for ln in journeys.read_text(encoding="utf-8").splitlines() if ln.strip()]
    if not lines:
        return [], []
    return [c.strip() for c in lines[0].split("\t")], lines[1:]


def _journey_rows(journeys: Path) -> list[dict[str, str]]:
    """Plain tab split, matching the driver's reader (no csv quoting of predicates)."""
    header, lines = _tsv_parts(journeys)
    return [dict(zip(header, [c.strip() for c in ln.split("\t")])) for ln in lines]


def filter_journeys(journeys: Path, tier: str, dest: Path) -> int:
    """Write one tier's declared rows to `dest`, keeping the original header.

    The gate, the byte ceilings and the driver all read this one file, so a
    tier flag can never leave a hidden row in the scorecard. A file with no
    tier column is a typed refusal, not a silent full run.
    """
    header, lines = _tsv_parts(journeys)
    if "tier" not in header:
        print(f"metric-gate: CANNOT-MEASURE — no tier column in {journeys}; "
              "declare a tier on every journey row", flush=True)
        return 3
    idx = header.index("tier")
    selected = lines if tier == "all" else [
        ln for ln in lines if (ln.split("\t")[idx:idx + 1] or [""])[0].strip() == tier
    ]
    dest.write_text("\n".join(["\t".join(header), *selected]) + "\n", encoding="utf-8")
    return 0


def byte_ceilings(journeys: Path) -> dict[str, int]:
    """step id -> max_bytes, when the journey file declares one."""
    out: dict[str, int] = {}
    if not journeys.is_file():
        return out
    header, lines = _tsv_parts(journeys)
    if "max_bytes" not in header:
        return out
    idx = header.index("max_bytes")
    for line in lines:
        cells = [c.strip() for c in line.split("\t")]
        if len(cells) <= idx or not cells[idx]:
            continue
        out[f"{cells[0]}.{cells[1]}"] = int(cells[idx])
    return out


def judge(out: Path, journeys: Path, min_samples: int, level_seconds: int = 0) -> int:
    """Score one scorecard against the rows it declared: 0 pass, 2 breach, 3 cannot-measure."""
    caps = byte_ceilings(journeys)
    rows = list(csv.DictReader(out.open(encoding="utf-8"), delimiter="\t"))
    declared = {f"{r['journey']}.{r['step']}" for r in _journey_rows(journeys)}
    seen = {row["id"].split("@")[0].removeprefix("journey.") for row in rows}
    missing = sorted(declared - seen)
    if missing:
        # A step that produced no sample is not a pass: the row would disappear from
        # the table and the gate would go green on less evidence than it declared.
        print(f"metric-gate: CANNOT-MEASURE — {len(missing)} declared step(s) produced no row: "
              + ", ".join(missing) + f"; raise --level-seconds (now {level_seconds})", flush=True)
        return 3
    breaches: list[str] = []
    thin = [r["id"] for r in rows if int(r["n"] or 0) < min_samples]
    if thin:
        # p95 over two samples is the max, so a thin row flips green/red run to run
        # and the gate becomes a coin toss instead of a budget check.
        print(f"metric-gate: CANNOT-MEASURE — {len(thin)} row(s) under {min_samples} samples: "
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
    return 2 if breaches else 0



def main(argv: list[str] | None = None) -> int:
    if "--selfcheck" in (list(sys.argv[1:]) if argv is None else list(argv)):
        return _selfcheck()
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--base-url", required=True)
    ap.add_argument("--driver", default=str(DEFAULT_DRIVER))
    ap.add_argument("--journeys", default=str(HERE / "metric-journeys.tsv"))
    ap.add_argument("--journeys-tier", choices=("all", "ci", "owner"), default="all",
                    help="judge only this tier of journeys (default all); the filter writes one temp TSV "
                         "that the driver, declared rows and byte ceilings all read")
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
    ap.add_argument("--selfcheck", action="store_true",
                    help="assert filter, refusal and breach paths without a server or the external driver")
    args = ap.parse_args(argv)

    driver, journeys, out = Path(args.driver), Path(args.journeys), Path(args.out)
    if not driver.is_file():
        print(f"metric-gate: REFUSED — driver not found at {driver} (set METRIC_LOAD_DRIVER)", flush=True)
        return 3
    temp_journeys: Path | None = None
    try:
        fd, name = tempfile.mkstemp(prefix="metric-journeys-", suffix=".tsv")
        os.close(fd)
        temp_journeys = Path(name)
        rc = filter_journeys(journeys, args.journeys_tier, temp_journeys)
        if rc:
            return rc
        selected = temp_journeys
        if not reachable(args.base_url):
            print(f"metric-gate: CANNOT-MEASURE — no server at {args.base_url}; a refused connection is not a pass", flush=True)
            return 3
        load = box_load()
        if load is None:
            print("metric-gate: box load UNKNOWN (psutil unavailable) -- the "
                  "latency rows cannot be qualified against a load. Install psutil, "
                  "or pass --allow-load and carry \"load unmeasured\" in the claim.",
                  flush=True)
            if not args.allow_load:
                return 3
        else:
            print(f"metric-gate: box load {load:.0f}% CPU (limit {args.max_load:.0f}%"
                  + ("; --allow-load: the load is part of this claim" if args.allow_load else "")
                  + ")", flush=True)
        if load is not None and load > args.max_load and not args.allow_load:
            print(f"metric-gate: CANNOT-MEASURE — the box is at {load:.0f}% CPU (limit "
                  f"{args.max_load:.0f}%); a latency row read now describes the queue, not the "
                  f"product. Wait for a quiet window, or pass --allow-load to measure anyway "
                  f"and carry the load in the claim.", flush=True)
            return 3

        out.parent.mkdir(parents=True, exist_ok=True)
        out.unlink(missing_ok=True)  # a wedged driver must not leave a stale scorecard to judge
        cmd = [sys.executable, str(driver), "--base-url", args.base_url, "--journeys", str(selected),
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
            proc = subprocess.run(cmd, capture_output=True, text=True, timeout=deadline, **no_window_kwargs({}))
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
        return judge(out, selected, args.min_samples, args.level_seconds)
    finally:
        if temp_journeys is not None:
            temp_journeys.unlink(missing_ok=True)


def _selfcheck() -> int:
    """Assertions only: no server, no external driver, no network call."""
    import contextlib
    import io
    import tempfile

    header = "journey\tstep\tmethod\tpath\tbody\texpect\tceiling\tmax_bytes\ttier"
    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        src = root / "journeys.tsv"
        src.write_text("\n".join([
            header,
            "boot\thealth\tGET\t/api/health\t\t\"ok\":true\t0.3\t4096\tci",
            "browse\tlist\tGET\t/api/archive/videos?limit=20\t\t\"videos\"\t1.0\t262144\tci",
            "live\tresolve\tGET\t/api/live/Kick?slug=gaules\t\t\"is_live\":true\t2.0\t262144\towner",
            "vod\topen\tPOST\t/api/preview/session\t{\"url\":\"https://www.youtube.com/watch?v=Pu7xsoh-K6k\"}\t\"session_id\"\t3.0\t262144\towner",
        ]) + "\n", encoding="utf-8")
        for tier, expected in (("all", {"boot.health", "browse.list", "live.resolve", "vod.open"}),
                               ("ci", {"boot.health", "browse.list"}),
                               ("owner", {"live.resolve", "vod.open"})):
            dest = root / f"{tier}.tsv"
            assert filter_journeys(src, tier, dest) == 0
            got = {f"{r['journey']}.{r['step']}" for r in _journey_rows(dest)}
            assert got == expected, f"{tier}: {got} != {expected}"
            assert dest.read_text(encoding="utf-8").splitlines()[0] == header

        no_tier = root / "no-tier.tsv"
        no_tier.write_text("\n".join([header.rsplit("\t", 1)[0],
                                      "boot\thealth\tGET\t/api/health\t\t\"ok\":true\t0.3\t4096"]) + "\n",
                           encoding="utf-8")
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc = filter_journeys(no_tier, "ci", root / "filtered.tsv")
        assert rc == 3 and str(no_tier) in buf.getvalue(), "missing tier must refuse by path"

        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc = main(["--base-url", "http://127.0.0.1:1", "--journeys", str(no_tier)])
        assert rc == 3 and str(no_tier) in buf.getvalue(), "default tier must refuse a missing column too"

        missing_driver = root / "no-driver.py"
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc = main(["--base-url", "http://127.0.0.1:1", "--driver", str(missing_driver),
                       "--journeys", str(src)])
        assert rc == 3 and str(missing_driver) in buf.getvalue(), "missing driver must refuse by path"

        declared = root / "one.tsv"
        declared.write_text("\n".join([header,
                                       "live\tresolve\tGET\t/api/live/Kick?slug=gaules\t\t\"is_live\":true\t2.0\t262144\towner"])
                            + "\n", encoding="utf-8")
        score_cols = ["id", "tier", "in_b", "out_b", "p50", "p95", "p99", "n", "ceiling",
                      "correctness", "verdict", "command"]
        over = root / "over.tsv"
        over.write_text("\t".join(score_cols) + "\n" + "\t".join([
            "journey.live.resolve@1u", "T2", "0", "1000", "1000.0", "1400.0", "1500.0", "10",
            "0.3", "PASS", "OVER", "synthetic"]) + "\n", encoding="utf-8")
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc = judge(over, declared, 5, 60)
        breach = [ln for ln in buf.getvalue().splitlines() if "BREACH" in ln]
        assert rc == 2 and breach and "journey.live.resolve@1u" in breach[0] \
            and "p95 1400.0 ms" in breach[0] and "ceiling 300 ms" in breach[0], buf.getvalue()

        empty = root / "empty.tsv"
        empty.write_text("\t".join(score_cols) + "\n", encoding="utf-8")
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc = judge(empty, declared, 5, 60)
        assert rc == 3 and "live.resolve" in buf.getvalue(), "no sample must be CANNOT-MEASURE"

        buf, err = io.StringIO(), io.StringIO()
        try:
            with contextlib.redirect_stdout(buf), contextlib.redirect_stderr(err):
                main(["--base-url", "http://127.0.0.1:1", "--journeys-tier", "nonsense",
                      "--journeys", str(src)])
        except SystemExit as exc:
            rc = int(exc.code or 0)
        else:
            rc = 0
        assert rc in (2, 3) and "invalid choice" in err.getvalue(), "bad tier must be a typed refusal"

    print("metric-gate selfcheck: tier both directions, missing driver, OVER breach, "
          "missing sample, bad tier — PASS", flush=True)
    return 0

if __name__ == "__main__":
    sys.exit(main())
