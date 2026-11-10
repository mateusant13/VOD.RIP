"""Pre-fix reproduction against the SHIPPED tools/delta_minimize.py.

Keeps the shipped bytes untouched: every arm drives the real CLI as a subprocess.

Arms
  HOLD-STDOUT   root exits immediately, a descendant inherits stdout and lives 8 s.
                Shipped: the trial returns only when the descendant lets go.
  ORPHAN-CLOSED root exits, a descendant closes stdio and lives 3 s, then writes
                a marker. Shipped: nothing ever signals it.
  PUBLISH-FAIL  force a publication error and read the surviving report fields.
  CONCURRENT    two writers, one out-dir, same input: do both publish?

Every arm reports elapsed seconds, rc, the verdict, and whether the marker was
written. A survivor is UNKNOWN, never NO-REPRO.
"""
import json
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

REPO = Path(__file__).resolve().parents[4]
TOOL = REPO / "tools" / "delta_minimize.py"

ORACLE = r'''import pathlib, subprocess, sys, time
mode = sys.argv[2]
text = pathlib.Path(sys.argv[1]).read_text(encoding="utf-8")
lines = text.splitlines()
if mode in ("pair", "hold", "orphan"):
    if "BAD" in lines and "PAIR" in lines:
        if mode == "hold":
            # a descendant inherits our stdout/stderr and outlives us
            subprocess.Popen([sys.executable, sys.argv[3], "8", sys.argv[4]])
            sys.exit(1)
        if mode == "orphan":
            subprocess.Popen([sys.executable, sys.argv[3], "3", sys.argv[4]],
                             stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            sys.exit(1)
        sys.exit(1)
    sys.exit(0)
raise SystemExit("bad mode")
'''

CHILD = r'''import pathlib, sys, time
time.sleep(float(sys.argv[1]))
pathlib.Path(sys.argv[2]).write_text("survived\n")
'''

NOISE = ["n1", "n2", "n3", "n4"]


def run_tool(case, out, oracle, mode, extra, timeout="1"):
    argv = [sys.executable, str(TOOL), "--input", str(case), "--out-dir", str(out),
            "--cmd", json.dumps([sys.executable, str(oracle), "{case}", mode,
                                 str(oracle.parent / "child.py"),
                                 str(oracle.parent / "marker.txt")]),
            "--timeout", timeout, "--max-trials", "40", *extra]
    started = time.monotonic()
    proc = subprocess.run(argv, capture_output=True, text=True, encoding="utf-8",
                          errors="replace", timeout=180)
    elapsed = time.monotonic() - started
    report = None
    if proc.stdout.strip().startswith("{"):
        report = json.loads(proc.stdout)
    return proc, report, elapsed


def hold_arm(root: Path, kind: str):
    oracle = root / "oracle.py"
    oracle.write_text(ORACLE, encoding="utf-8", newline="\n")
    (root / "child.py").write_text(CHILD, encoding="utf-8", newline="\n")
    marker = root / "marker.txt"
    if marker.exists():
        marker.unlink()
    case = root / ("case-%s.txt" % kind)
    case.write_text("\n".join(NOISE + ["BAD", "PAIR"]) + "\n", encoding="utf-8",
                    newline="\n")
    out = root / ("out-" + kind)
    proc, report, elapsed = run_tool(case, out, oracle, kind, [])
    at_return = marker.exists()
    # the descendant's own delay is 8 s (hold) / 3 s (orphan); sample past it
    grace = 9.0 if kind == "hold" else 4.0
    deadline = time.monotonic() + grace
    while time.monotonic() < deadline and not marker.exists():
        time.sleep(0.1)
    return {
        "arm": kind,
        "rc": proc.returncode,
        "elapsed_s": round(elapsed, 2),
        "verdict": (report or {}).get("verdict"),
        "reason": (report or {}).get("reason"),
        "marker_at_return": at_return,
        "marker_after": marker.exists(),
        "marker_appeared_within_s": round(elapsed + grace, 1),
    }


def publish_fail_arm(root: Path):
    """A directory where runs/ has to be created but the top-level pair is blocked."""
    oracle = root / "oracle.py"
    oracle.write_text(ORACLE, encoding="utf-8", newline="\n")
    (root / "child.py").write_text(CHILD, encoding="utf-8", newline="\n")
    case = root / "case-pub.txt"
    case.write_text("BAD\nPAIR\n", encoding="utf-8", newline="\n")
    out = root / "out-pub"
    out.mkdir(parents=True, exist_ok=True)
    # a directory sitting where neighbor.txt must go makes the pair write fail
    (out / "neighbor.txt").mkdir()
    proc, report, elapsed = run_tool(case, out, oracle, "pair", [], timeout="20")
    return {"arm": "publish-fail", "rc": proc.returncode,
            "elapsed_s": round(elapsed, 2),
            "verdict": (report or {}).get("verdict"),
            "reason": (report or {}).get("reason"),
            "artifacts": (report or {}).get("artifacts"),
            "retained": (report or {}).get("retained"),
            "removed": (report or {}).get("removed"),
            "elements_out": (report or {}).get("elements_out"),
            "neighbor_elements": (report or {}).get("neighbor_elements")}


def concurrent_arm(root: Path):
    oracle = root / "oracle.py"
    oracle.write_text(ORACLE, encoding="utf-8", newline="\n")
    (root / "child.py").write_text(CHILD, encoding="utf-8", newline="\n")
    elements = ["BAD"] + ["n%d" % i for i in range(8)] + ["PAIR"]
    case = root / "case-conc.txt"
    case.write_text("\n".join(elements) + "\n", encoding="utf-8", newline="\n")
    out = root / "out-conc"
    argv = [sys.executable, str(TOOL), "--input", str(case), "--out-dir", str(out),
            "--cmd", json.dumps([sys.executable, str(oracle), "{case}", "pair"]),
            "--timeout", "20", "--max-trials", "200"]
    procs = [subprocess.Popen(argv, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                             text=True, encoding="utf-8") for _ in range(2)]
    outs = [p.communicate(timeout=180) for p in procs]
    reports = []
    for stdout, _ in outs:
        reports.append(json.loads(stdout) if stdout.strip().startswith("{") else None)
    archives = sorted(p.name for p in (out / "runs").glob("*") if p.is_dir()) \
        if (out / "runs").exists() else []
    top = None
    if (out / "report.json").exists():
        top = json.loads((out / "report.json").read_text(encoding="utf-8"))
    return {"arm": "concurrent",
            "rcs": [p.returncode for p in procs],
            "run_ids": [(r or {}).get("run_id") for r in reports],
            "run_ids_equal": len({(r or {}).get("run_id") for r in reports}) == 1,
            "archives": archives,
            "archive_count": len(archives),
            "top_verdict": (top or {}).get("verdict"),
            "top_reason": (top or {}).get("reason"),
            "top_run_id": (top or {}).get("run_id"),
            "pair_present": (out / "minimal.txt").exists()}


def main():
    root = Path(tempfile.mkdtemp(prefix="probe-repro-"))
    try:
        results = [hold_arm(root, "orphan"), hold_arm(root, "hold"),
                   publish_fail_arm(root), concurrent_arm(root)]
    finally:
        shutil.rmtree(root, ignore_errors=True)
    print(json.dumps(results, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
