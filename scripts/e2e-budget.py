#!/usr/bin/env python3
"""One JSON line per e2e budget row, so the 3 s claim has a gate that can fail.

WHY THIS EXISTS: `benchmarks/budgets.json` had two e2e rows that parsed the
harness's own WALL TIME with a 600 000 ms ceiling. An adversarial review called
them decorative and was right: a 10-minute ceiling on a 60 s verifier can never
fire, so "the preview starts inside 3 s" had no standing gate anywhere in the
tree - the number existed in the ledger and in prose, never in a rail.

WHAT IT PARSES: the verifier prints one `BUDGET_JSON {...}` line as its last
machine output (`scripts/verify-live-preview-3s.mjs`), and `metric-gate.py`
prints `metric-gate: N rows, M breach(es)`. A run that made NO claim (the
verifier exits 2/3 for an unreachable app, a missing player or an instrument
fault) prints no BUDGET_JSON on purpose: this wrapper then emits nulls and the
budget folds the row as CANNOT-MEASURE. A measurement nobody could take is never
a green.

    py -3 scripts/e2e-budget.py --live     # -> {"first_playable_ms": ..., ...}
    py -3 scripts/e2e-budget.py --journeys # -> {"journey_breaches": ..., ...}

Exit code 0 always: the budget rail reads the JSON, not this script's status. A
parse failure prints an `error` key instead of inventing a zero.
"""
from __future__ import annotations

import sys as _sys
from pathlib import Path as _Path
_sys.path.insert(0, str(_Path(__file__).resolve().parent / 'lib'))
from hidden_exec import no_window_kwargs  # noqa: E402

import json
import re
import subprocess
import sys

ROOT = __file__.rsplit("scripts", 1)[0].rstrip("\\/")


def _run(argv: list[str], timeout: float) -> tuple[int, str]:
    try:
        proc = subprocess.run(argv, cwd=ROOT, capture_output=True, text=True,
                              encoding="utf-8", errors="replace", timeout=timeout, **no_window_kwargs({}), )
        return proc.returncode, (proc.stdout or "") + (proc.stderr or "")
    except (OSError, subprocess.TimeoutExpired) as exc:
        return 127, f"{type(exc).__name__}: {exc}"


def live() -> dict:
    rc, out = _run(["node", "scripts/verify-live-preview-3s.mjs"], timeout=600.0)
    payload = None
    for line in out.splitlines():
        if line.startswith("BUDGET_JSON "):
            try:
                payload = json.loads(line[len("BUDGET_JSON "):])
            except ValueError:
                payload = None
    if payload is None:
        return {"first_playable_ms": None, "arms_failed": None, "rc": rc,
                "note": "the verifier made no claim (no BUDGET_JSON): unreachable app, "
                        "no player, or an instrument fault - CANNOT-MEASURE, not a pass"}
    payload["rc"] = rc
    return payload


def journeys() -> dict:
    rc, out = _run(["py", "-3", "scripts/metric-gate.py", "--base-url", "http://localhost:7897"],
                   timeout=1200.0)
    m = re.search(r"metric-gate: (\d+) rows, (\d+) breach", out)
    if not m:
        # Carry the gate's own sentence: "no scorecard line" is the symptom, and the
        # refusal it printed ("the box is at 97% CPU", "no server at ...", "driver
        # exceeded 480s") is the cause a reader needs. A null without a reason is a
        # rival of the false green this wrapper exists to kill.
        why = [ln.strip() for ln in out.splitlines() if ln.strip().startswith("metric-gate:")]
        return {"journey_breaches": None, "rc": rc,
                "note": (why[-1] if why else f"metric-gate printed nothing (rc {rc}, no driver, "
                        f"no server, or a refused run)") + " - CANNOT-MEASURE, not a pass"}
    return {"journey_breaches": int(m.group(2)), "journey_rows": int(m.group(1)), "rc": rc}


def main(argv: list[str]) -> int:
    mode = argv[0] if argv else ""
    if mode == "--live":
        print(json.dumps(live()))
        return 0
    if mode == "--journeys":
        print(json.dumps(journeys()))
        return 0
    print("usage: e2e-budget.py --live | --journeys")
    print(json.dumps({"error": "no mode"}))
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
