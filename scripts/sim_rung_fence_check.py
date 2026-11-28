#!/usr/bin/env python
"""EVERY row must name a fence that EXISTS under the repo, whatever its rung, and the ledger must say so.

Why this file exists: `sim_memory.py`'s predict/observe/record verbs carry no `enforced_by` field, so every
graduated row in `revival/sim.jsonl` is fenced by hand-editing the row -- a habit, not a rule. Measured
2026-11-27: `generation-release-wiring` sat at `precommit_gate` with `enforced_by` empty and no rail running its
pytest file, and the seat caught it before I did. The same day two rows lost the field in a merge because nothing
checked it. So the check runs at commit time:

EVERY row must carry a fence that NAMES AN ARTIFACT, whatever its rung: an empty field, or a field that names
no path at all (`nope`, `the harness`), reads as a fence without being one. Backslashes are normalised to slashes
first, because `harness\\rails\\x.py` is the natural Windows spelling of a claim, not the absence of one -- measured
2026-11-27 by the seat: before this, a backslash path and a bare filename both passed rc 0 unjudged. The rule is
enforced for EVERY row, not only the gate rungs, because one rule is the one a fencer remembers; the docstring
said exactly that while `judge()` was already doing it, and this file's first line was the stale half.

A relative token must exist UNDER THE REPO ROOT, and an absolute one is judged as absolute. A path that only
resolves against the process's cwd is not a fence to this repo -- measured 2026-11-27: `cwd_only.py` passed rc 0
while the repo had no such file.

Exit codes: 0 clean, 2 a row is unfenced, 3 the ledger is missing/unreadable (refusal, never green).
`--selftest` builds ledgers in memory and pins both directions.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import sys
import tempfile
from pathlib import Path

GATE_RUNGS = ("native_tool", "precommit_gate", "structural_fix")
# A fence names an artifact. `\` is normalised to `/` BEFORE this runs (see judge()), so one pattern covers both
# spellings; a bare filename with an extension counts too, because `fail_fast_audit.py (the gate)` claims a file
# even without a directory; and `:` is IN the class so `C:/dev/x.py` keeps its drive letter -- measured 2026-11-27
# by the seat, a pattern without it matched `dev/x.py` and judged an absolute fence against the repo root. A token
# with no extension is only accepted when it carries a separator, so the word `daily` is never mistaken for a path.
ARTIFACT = re.compile(r"([\w:./-]+\.[A-Za-z0-9]{1,8}\b|(?:[\w.-]+/)+[\w.-]+)")
# `C:name` (a letter, a colon, no slash) is drive-relative on Windows: real to the shell, meaningless to the repo.
DRIVE_RELATIVE = re.compile(r"^[A-Za-z]:(?!/|$)")


def rows_of(path: Path) -> list[dict]:
    out = []
    for line in path.read_text(encoding="utf-8").splitlines():
        if line.strip():
            out.append(json.loads(line))
    return out


def fence_exists(token: str, root: Path) -> bool:
    """Judge a fence against the repo root. `pathlib` keeps an absolute drive-letter part as itself, so one join
    covers both spellings; `Path(token).exists()` was an OR-arm here and it judged the PROCESS CWD, so a fence
    naming a file wherever the shell stood passed rc 0 -- measured 2026-11-27: `cwd_only.py` under a scratch cwd
    returned no problems while the repo held no such file. `C:x.py` is not absolute to Windows and pathlib would
    resolve it against the drive's cwd again, so it is refused rather than joined.
    """
    if DRIVE_RELATIVE.match(token):
        return False
    return (root / token).exists()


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
        if not any(fence_exists(n, root) for n in named):
            problems.append(
                f"{cid}: rung={rung} names {named[0]} which does not exist under {root} "
                f"(a fence must resolve against the repo root or be absolute)"
            )
    return problems


def selftest() -> int:
    """Pins both directions for every rung, and runs the whole table from a cwd that is NOT the repo.

    The table is the count: `len(cases)` is what the label prints, so an arm cannot exist without being run and
    the label cannot advertise one that is not in the table. Running it under a scratch cwd is what makes the
    cwd arm below a real falsifier -- a `Path(token).exists()` OR-arm judged the process cwd, so `cwd_only.py`
    passed rc 0 while the repo had no such file (measured 2026-11-27).
    """
    root = Path(__file__).resolve().parent.parent
    cases = [
        # title, rows, expected problem count, a substring the report must carry (None = no message check)
        ("gate rung without a fence",
         [{"root_cause_id": "a", "defense_rung": "precommit_gate", "enforced_by": ""}], 1, "no enforced_by"),
        ("gate rung with a real one",
         [{"root_cause_id": "b", "defense_rung": "precommit_gate",
           "enforced_by": ".githooks/pre-commit (ruff F821 on staged *.py)"}], 0, None),
        ("cli row naming a real test",
         [{"root_cause_id": "c", "defense_rung": "cli",
           "enforced_by": "py -3 -m pytest backend/tests/test_settings_replace_retry.py"}], 0, None),
        ("gate rung naming a missing artifact",
         [{"root_cause_id": "d", "defense_rung": "structural_fix", "enforced_by": "nope/gone.py (x)"}], 1,
         "does not exist"),
        # a backslash path is the natural Windows spelling of a claim, not the absence of one
        ("backslash path that exists",
         [{"root_cause_id": "e1", "defense_rung": "precommit_gate",
           "enforced_by": "harness\\angulos.tsv (the table)"}], 0, None),
        ("backslash path that does not exist",
         [{"root_cause_id": "e", "defense_rung": "precommit_gate",
           "enforced_by": "harness\\rails\\fail_fast_audit.py (x)"}], 1, "does not exist"),
        ("bare filename that exists",
         [{"root_cause_id": "f1", "defense_rung": "cli", "enforced_by": "gate.toml (the tiers)"}], 0, None),
        ("bare filename that does not exist",
         [{"root_cause_id": "f", "defense_rung": "precommit_gate", "enforced_by": "fail_fast_audit.py (x)"}], 1,
         "does not exist"),
        ("cli row with an empty field",
         [{"root_cause_id": "g", "defense_rung": "cli", "enforced_by": ""}], 1, "no enforced_by"),
        ("fence that names no path",
         [{"root_cause_id": "h", "defense_rung": "cli", "enforced_by": "the harness says so"}], 1,
         "names no artifact"),
        # the drive letter must survive the token scan; a file OUTSIDE the repo, so no repo twin can green it
        ("absolute fence that exists",
         [{"root_cause_id": "i", "defense_rung": "cli",
           "enforced_by": "C:/Windows/win.ini (a real absolute file)"}], 0, None),
        ("absolute fence that does not exist",
         [{"root_cause_id": "j", "defense_rung": "precommit_gate",
           "enforced_by": "C:/no/such/dir/fail_fast_audit.py (x)"}], 1, "does not exist"),
        # drive-RELATIVE `C:x.py` is not absolute to Windows and pathlib resolves it against the drive's cwd
        ("drive-relative fence is refused",
         [{"root_cause_id": "k", "defense_rung": "cli",
           "enforced_by": f"C:{Path('scripts/sim_rung_fence_check.py').as_posix()} (x)"}], 1, "does not exist"),
        # EVERY rung, not only the gate rungs: the docstring's promise, so an `if rung not in GATE_RUNGS` guard
        # inside judge() turns these two red
        ("prose row with an empty field",
         [{"root_cause_id": "l", "defense_rung": "prose", "enforced_by": ""}], 1, "no enforced_by"),
        ("prose row naming a real artifact",
         [{"root_cause_id": "m", "defense_rung": "prose", "enforced_by": "revival/sim.jsonl"}], 0, None),
        ("fence that only exists in the cwd",
         [{"root_cause_id": "n", "defense_rung": "cli", "enforced_by": "cwd_only.py (x)"}], 1, "does not exist"),
    ]
    scratch = tempfile.mkdtemp()
    previous = os.getcwd()
    try:
        Path(scratch, "cwd_only.py").write_text("", encoding="utf-8")
        os.chdir(scratch)
        for title, rows, want, needle in cases:
            problems = judge(rows, root)
            assert len(problems) == want, (rows[0]["root_cause_id"], title, problems, want)
            if needle:
                assert needle in problems[0], (rows[0]["root_cause_id"], title, needle, problems[0])
        # the regex must hand the resolver a whole absolute token, not just `/dev/x.py` after eating the drive
        tokens = ARTIFACT.findall("C:/dev/x.py")
        assert tokens and tokens[0] == "C:/dev/x.py", tokens
        # the ledger path is positional, so the acceptance invocation cannot silently judge the default file
        assert cli_parser().parse_args(["revival/sim.jsonl"]).file == "revival/sim.jsonl"
    finally:
        os.chdir(previous)
        shutil.rmtree(scratch, ignore_errors=True)
    print(f"sim_rung_fence_check selftest: ok ({len(cases) + 2} arms) - "
          + "; ".join([c[0] for c in cases] + ["absolute token keeps its drive", "positional ledger path"]))
    return 0


def cli_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser()
    ap.add_argument("file", nargs="?", default="revival/sim.jsonl", help="ledger to judge")
    ap.add_argument("--root", default=".", help="repo root a relative fence must resolve under")
    ap.add_argument("--selftest", action="store_true")
    return ap


def main() -> int:
    args = cli_parser().parse_args()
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
