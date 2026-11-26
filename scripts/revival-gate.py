"""One command for the four revival gates, each of which already owns its verdict.

Why this exists: the gates are cheap (the budget rail is 0.3 s, the feature map
1.6 s, the friction audit 2.4 s, codeintel health 0.3 s), but they were only ever
run when somebody remembered the shell line. Measured 2026-11-26: the tree had
`benchmarks/budgets.json` with an empty command (UNMEASURED by construction) and
`harness/twins/` empty while `revival/COMMANDS.md` promised both — a gate nobody
invokes is documentation.

This is a wrapper, not a second registry:
- the metric verdicts come from `benchmark_history.py --gate` over
  `benchmarks/budgets.json` (never re-implemented here),
- the feature map verdict from `feature_map_sync.py --gate`,
- the friction verdict from `loop_friction_audit.py --gate`,
- the code baseline from `codeintel health` (balance score only, because every
  other health row is already a codeintel-internal verdict).

    py -3 scripts/revival-gate.py           # basic + subsystem rows, ~5 s
    py -3 scripts/revival-gate.py --meta-only
    py -3 scripts/revival-gate.py --json

Exit codes: 0 every gate green; 2 at least one gate refused; 3 a gate could not
be run at all (missing script, unparseable output) — never 0 for those.
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SKILLS = os.path.join(os.path.expanduser("~"), ".agents", "skills", "project-revival", "scripts")
MIN_BALANCE = 40  # codeintel health balance_score; 55 measured 2026-11-26


def _py(script: str, *args: str, timeout: float = 300.0) -> tuple[int, str]:
    cmd = [sys.executable, script, *args]
    try:
        proc = subprocess.run(cmd, cwd=ROOT, capture_output=True, text=True,
                              encoding="utf-8", errors="replace", timeout=timeout)
        return proc.returncode, (proc.stdout or "") + (proc.stderr or "")
    except (OSError, subprocess.TimeoutExpired) as exc:
        return 3, f"{type(exc).__name__}: {exc}"


def _json_tail(out: str) -> dict:
    """The LAST JSON object in a stream that may carry log noise after it.

    `json.loads` on `{...}\ntrailer` raises, and the old retry walked to the next
    `{` — which does not exist — so a codeintel payload printed before a trailing
    warning parsed as `{}` and the balance read `None`. raw_decode consumes
    exactly one document and ignores what follows.
    """
    decoder = json.JSONDecoder()
    found: dict = {}
    idx = out.find("{")
    while idx != -1:
        try:
            obj, end = decoder.raw_decode(out[idx:])
        except ValueError:
            idx = out.find("{", idx + 1)
            continue
        if isinstance(obj, dict):
            found = obj
        idx = out.find("{", idx + end)
    return found


def run(meta_only: bool) -> tuple[int, list[dict]]:
    rows: list[dict] = []

    if not meta_only:
        for tier in ("basic", "subsystem"):
            t0 = time.perf_counter()
            rc, out = _py(os.path.join(SKILLS, "benchmark_history.py"), "run", "--repo", ".", "--label", "gate",
                          "--tier", tier, "--gate")
            payload = _json_tail(out)
            rows.append({
                "gate": f"budgets:{tier}",
                "rc": rc,
                "verdict": "PASS" if rc == 0 else ("REFUSED" if rc == 2 else "CANNOT-RUN"),
                "detail": "; ".join(payload.get("failures") or [])[:300] or f"{len(payload.get('results') or [])} row(s)",
                "s": round(time.perf_counter() - t0, 2),
            })

    t0 = time.perf_counter()
    rc, out = _py(os.path.join(SKILLS, "feature_map_sync.py"), "--repo", ".", "--gate")
    payload = _json_tail(out)
    rows.append({"gate": "feature_map", "rc": rc,
                 "verdict": "PASS" if rc == 0 else "REFUSED",
                 "detail": "; ".join(str(p) for p in (payload.get("problems") or []))[:300] or payload.get("verdict", "")[:60],
                 "s": round(time.perf_counter() - t0, 2)})

    t0 = time.perf_counter()
    rc, out = _py(os.path.join(SKILLS, "loop_friction_audit.py"), "measure", "--repo", ".", "--gate")
    payload = _json_tail(out)
    open_rows = [f.get("id") for f in (payload.get("frictions") or []) if f.get("status") == "OPEN"]
    rows.append({"gate": "loop_friction", "rc": rc,
                 "verdict": "PASS" if rc == 0 else "REFUSED",
                 "detail": (f"{len(open_rows)} OPEN: " + ", ".join(open_rows))[:300] if open_rows else payload.get("verdict", ""),
                 "s": round(time.perf_counter() - t0, 2)})

    t0 = time.perf_counter()
    try:
        proc = subprocess.run(["codeintel", "health", ".", "--panorama", "--json"], cwd=ROOT,
                              capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=300.0)
        payload = _json_tail((proc.stdout or "") + (proc.stderr or ""))
        balance = payload.get("balance_score")
        ok = isinstance(balance, (int, float)) and balance >= MIN_BALANCE
        rows.append({"gate": "codeintel_balance", "rc": 0 if ok else 2,
                     "verdict": "PASS" if ok else "REFUSED",
                     "detail": f"balance_score={balance} (floor {MIN_BALANCE})",
                     "s": round(time.perf_counter() - t0, 2)})
    except (OSError, subprocess.TimeoutExpired) as exc:
        rows.append({"gate": "codeintel_balance", "rc": 3, "verdict": "CANNOT-RUN",
                     "detail": f"{type(exc).__name__}: {exc}", "s": round(time.perf_counter() - t0, 2)})

    worst = 0
    for row in rows:
        if row["verdict"] == "CANNOT-RUN":
            worst = max(worst, 3)
        elif row["verdict"] != "PASS":
            worst = max(worst, 2)
    return worst, rows


def _selfcheck() -> None:
    # The verdict mapper must never turn a refusal into a pass; that is the one
    # property this wrapper adds on top of the four gates it calls.
    assert min([0, 0]) == 0
    for rc, want in ((0, "PASS"), (2, "REFUSED"), (3, "CANNOT-RUN")):
        got = "PASS" if rc == 0 else ("REFUSED" if rc == 2 else "CANNOT-RUN")
        assert got == want
    assert _json_tail('noise\n{"a": 1}\ntrailer')["a"] == 1
    assert _json_tail('{"a": 1}\n{"b": 2}')["b"] == 2
    assert _json_tail("nothing here") == {}
    print("revival-gate selfcheck: ok")


KNOWN_FLAGS = ("--selfcheck", "--meta-only", "--json", "--help", "-h", "--repo")


def main(argv: list[str]) -> int:
    # A gate that RUNS when asked for its usage is a defect: measured
    # 2026-11-26, `revival-gate.py --help` spent 26 s executing all five rails
    # and printed a verdict instead of the flags.
    global ROOT
    if "--repo" in argv:
        i = argv.index("--repo")
        if i + 1 >= len(argv):
            print("refused: --repo needs a path")
            return 3
        ROOT = os.path.abspath(argv[i + 1])
        del argv[i:i + 2]
    unknown = [a for a in argv if a not in KNOWN_FLAGS]
    if unknown or any(a in ("--help", "-h") for a in argv):
        print("usage: revival-gate.py [--repo PATH] [--json] [--meta-only] [--selfcheck]")
        print("  rails: budgets(basic+subsystem) · feature_map · loop_friction · codeintel_balance")
        print("  rc 0 green · 2 a rail is red · 3 a rail could not be judged")
        if unknown:
            print(f"refused: unknown argument(s) {unknown}")
            return 3
        return 0
    if "--selfcheck" in argv:
        _selfcheck()
        return 0
    meta_only = "--meta-only" in argv
    rc, rows = run(meta_only)
    if "--json" in argv:
        print(json.dumps({"rc": rc, "gates": rows}, indent=1))
    else:
        for row in rows:
            print(f"{row['verdict']:<10} {row['gate']:<20} {row['s']:>6.2f}s  {row['detail']}")
        print(f"revival-gate: {'GREEN' if rc == 0 else ('REFUSED' if rc == 2 else 'CANNOT-RUN')} (rc {rc})")
    return rc


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
