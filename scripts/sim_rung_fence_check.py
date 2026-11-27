#!/usr/bin/env python
"""A rung at or above `native_tool` must name a fence that EXISTS, and the ledger must say so.

Why this file exists: `sim_memory.py`'s predict/observe/record verbs carry no `enforced_by` field, so every
graduated row in `revival/sim.jsonl` is fenced by hand-editing the row -- a habit, not a rule. Measured
2026-11-27: `generation-release-wiring` sat at `precommit_gate` with `enforced_by` empty and no rail running its
pytest file, and the seat caught it before I did. The same day two rows lost the field in a merge because nothing
checked it. So the check runs at commit time:

EVERY row must carry a fence that NAMES AN ARTIFACT, whatever its rung: an empty field, or a field that names
no path at all (`nope`, `the harness`), reads as a fence without being one. Backslashes are normalised to slashes
first, because `harness\\rails\\x.py` is the natural Windows spelling of a claim, not the absence of one -- measured
2026-11-27 by the seat: before this, a backslash path and a bare filename both passed rc 0 unjudged.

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
# A fence names an artifact. `\` is normalised to `/` BEFORE this runs (see judge()), so one pattern covers both
# spellings; a bare filename with an extension counts too, because `fail_fast_audit.py (the gate)` claims a file
# even without a directory; and `:` is IN the class so `C:/dev/x.py` keeps its drive letter -- measured 2026-11-27
# by the seat, a pattern without it matched `dev/x.py` and judged an absolute fence against the repo root. A token
# with no extension is only accepted when it carries a separator, so the word `daily` is never mistaken for a path.
ARTIFACT = re.compile(r"([\w:./-]+\.[A-Za-z0-9]{1,8}\b|(?:[\w.-]+/)+[\w.-]+)")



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
        if not fence:
            problems.append(f"{cid}: rung={rung} with no enforced_by - a row without a fence is prose")
            continue
        normalised = fence.replace("\\", "/")
        named = [n for n in ARTIFACT.findall(normalised) if not n.startswith("http")]
        if not named:
            problems.append(f"{cid}: rung={rung} names no artifact - a fence that names nothing reads as a fence")
            continue
        if not any((root / n).exists() or Path(n).exists() for n in named):
            problems.append(f"{cid}: rung={rung} names {named[0]} which does not exist under {root}")
    return problems


def selftest() -> int:
    root = Path(__file__).resolve().parent.parent
    cases = [
        ("gate rung without a fence", [{"root_cause_id": "a", "defense_rung": "precommit_gate", "enforced_by": ""}], 1),
        ("gate rung with a real one", [{"root_cause_id": "b", "defense_rung": "precommit_gate",
                                        "enforced_by": ".githooks/pre-commit (ruff F821 on staged *.py)"}], 0),
        ("cli row naming a real test", [{"root_cause_id": "c", "defense_rung": "cli",
                                         "enforced_by": "py -3 -m pytest backend/tests/test_settings_replace_retry.py"}], 0),
        ("gate rung naming a missing artifact", [{"root_cause_id": "d", "defense_rung": "structural_fix",
                                                  "enforced_by": "nope/gone.py (x)"}], 1),
        # the seat's three crafted arms, 2026-11-27: a backslash path is a claim, a bare filename is a claim, and a
        # cli row with an empty field is prose
        ("backslash path that does not exist", [{"root_cause_id": "e", "defense_rung": "precommit_gate",
                                                 "enforced_by": "harness\\rails\\fail_fast_audit.py (x)"}], 1),
        ("bare filename that does not exist", [{"root_cause_id": "f", "defense_rung": "precommit_gate",
                                                "enforced_by": "fail_fast_audit.py (x)"}], 1),
        ("cli row with an empty field", [{"root_cause_id": "g", "defense_rung": "cli", "enforced_by": ""}], 1),
        ("fence that names no path", [{"root_cause_id": "h", "defense_rung": "cli",
                                       "enforced_by": "the harness says so"}], 1),
        # the seat's SECOND round, 2026-11-27: the drive letter must survive the token scan, both when the file
        # exists (absolute fence, judged as absolute) and when it does not (refused, not silently ignored)
        ("absolute drive-letter fence that exists", [{"root_cause_id": "i", "defense_rung": "cli",
                                                      "enforced_by": "C:/Windows/win.ini (a real absolute file)"}], 0),
        ("drive-letter fence that does not exist", [{"root_cause_id": "j", "defense_rung": "precommit_gate",
                                                     "enforced_by": "C:/no/such/dir/fail_fast_audit.py (x)"}], 1),
    ]
    for title, rows, want in cases:
        got = len(judge(rows, root))
        assert got == want, (rows[0]["root_cause_id"], title, got, want)
    print(f"sim_rung_fence_check selftest: ok ({len(cases)} arms) - " + "; ".join(c[0] for c in cases))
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
