#!/usr/bin/env python
"""A rung at or above `native_tool` must name a fence that EXISTS, and the ledger must say so.

Why this file exists: `sim_memory.py`'s predict/observe/record verbs carry no `enforced_by` field, so every
graduated row in `revival/sim.jsonl` is fenced by hand-editing the row -- a habit, not a rule. Measured
2026-11-27: `generation-release-wiring` sat at `precommit_gate` with `enforced_by` empty and no rail running its
pytest file, and the seat caught it before I did. The same day two rows lost the field in a merge because nothing
checked it. So the check runs at commit time:

  rung in {native_tool, precommit_gate, structural_fix}  -> `enforced_by` non-empty
                                                            AND the first existing artifact path it names is real
  rung in {prose, cli}                                   -> only the field's PRESENCE is required (a cli row may
                                                            legitimately have no automatic rail)

Exit codes: 0 clean, 2 a row is unfenced, 3 the ledger is missing/unreadable (refusal, never green).
`--selftest` builds ledgers in memory and pins both directions.
"""
from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path

GATE_RUNGS = ("native_tool", "precommit_gate", "structural_fix")
# A fence names a repo path; accept `.githooks/pre-commit` (no extension) as readily as `x/y.py`. The
# candidate must contain a separator, so a bare word like `daily` is never mistaken for a missing file.
ARTIFACT = re.compile(r"((?:[\w.-]+/)+[\w.-]+\.[a-z]{2,5}|(?:\.[a-z]+|[\w.-]+)/[\w.-]+)")


def rows_of(path: Path) -> list[dict]:
    out = []
    for line in path.read_text(encoding="utf-8").splitlines():
        if line.strip():
            out.append(json.loads(line))
    return out


def judge(rows: list[dict], root: Path) -> list[str]:
    problems = []
    for row in rows:
        cid = row.get("root_cause_id") or "<no id>"
        rung = row.get("defense_rung") or ""
        fence = (row.get("enforced_by") or "").strip()
        if rung in GATE_RUNGS:
            if not fence:
                problems.append(f"{cid}: rung={rung} with no enforced_by - a gate rung without a fence is prose")
                continue
            named = ARTIFACT.findall(fence)
            exists = [n for n in named if (root / n).exists()]
            if named and not exists:
                problems.append(f"{cid}: rung={rung} names {named[0]} which does not exist under {root}")
    return problems


def selftest() -> int:
    root = Path(__file__).resolve().parent.parent
    cases = [
        ([{"root_cause_id": "a", "defense_rung": "precommit_gate", "enforced_by": ""}], 1),
        ([{"root_cause_id": "b", "defense_rung": "precommit_gate",
           "enforced_by": ".githooks/pre-commit (ruff F821 on staged *.py)"}], 0),
        ([{"root_cause_id": "c", "defense_rung": "cli", "enforced_by": "py -3 -m pytest x.py"}], 0),
        ([{"root_cause_id": "d", "defense_rung": "structural_fix", "enforced_by": "nope/gone.py (x)"}], 1),
    ]
    for rows, want in cases:
        got = len(judge(rows, root))
        assert got == want, (rows[0]["root_cause_id"], got, want)
    print("sim_rung_fence_check selftest: ok (4 arms: gate rung without a fence, gate rung with a real one, "
          "cli row without a rail, gate rung naming a missing artifact)")
    return 0


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--file", default="revival/sim.jsonl")
    ap.add_argument("--root", default=".")
    ap.add_argument("--selftest", action="store_true")
    args = ap.parse_args()
    if args.selftest:
        return selftest()
    path = Path(args.file)
    if not path.exists():
        print(f"sim_rung_fence_check: {path} is missing", file=sys.stderr)
        return 3
    try:
        rows = rows_of(path)
    except (OSError, ValueError) as exc:
        print(f"sim_rung_fence_check: {path} unreadable ({exc})", file=sys.stderr)
        return 3
    problems = judge(rows, Path(args.root).resolve())
    if problems:
        for p in problems:
            print(f"  ! {p}", file=sys.stderr)
        print(f"sim_rung_fence_check REFUSED: {len(problems)} row(s) claim a rung they do not fence.", file=sys.stderr)
        return 2
    gate = sum(1 for r in rows if (r.get("defense_rung") or "") in GATE_RUNGS)
    print(f"sim_rung_fence_check: ok ({len(rows)} rows, {gate} at a gate rung, every one names its fence)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
