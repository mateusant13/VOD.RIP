"""Pin suite-gate slice coverage: every backend/tests/test_*.py is named.

Run `py -3 scripts/check_slice_coverage.py` (or `--selftest`). Exit codes:
  0  every test file is matched by a slice glob or named in the allowlist
  2  a coverage hole (or a stale allowlist entry) exists
  3  CANNOT-MEASURE - the registry or the allowlist is unreadable/malformed

SLICES is read from suite-gate.py's AST, so this checker cannot drift from the
registry it guards. The allowlist is a JSON array of filenames; lines starting
with '#' carry the per-file justification (JSON has no comments).
"""
from __future__ import annotations

import argparse
import ast
import json
import sys
import tempfile
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
GATE = REPO / "scripts" / "suite-gate.py"
ALLOWLIST = REPO / "scripts" / "slice_coverage_allow.json"
TESTS = REPO / "backend" / "tests"


class CannotMeasure(Exception):
    """The predicate itself is unavailable; never report a green verdict."""


def slice_globs(path: Path) -> dict[str, list[str]]:
    """Read SLICES from a suite-gate.py without importing or duplicating it."""
    try:
        tree = ast.parse(path.read_text(encoding="utf-8"))
    except (OSError, SyntaxError) as exc:
        raise CannotMeasure("cannot parse %s: %s" % (path, exc)) from exc
    for node in tree.body:
        if isinstance(node, ast.Assign) and any(
            isinstance(t, ast.Name) and t.id == "SLICES" for t in node.targets
        ):
            try:
                value = ast.literal_eval(node.value)
            except (ValueError, TypeError) as exc:
                raise CannotMeasure("SLICES in %s is not a literal: %s" % (path, exc)) from exc
            if not isinstance(value, dict) or not all(
                isinstance(k, str) and isinstance(v, list)
                and all(isinstance(p, str) for p in v)
                for k, v in value.items()
            ):
                raise CannotMeasure("SLICES in %s is not dict[str, list[str]]" % path)
            return value
    raise CannotMeasure("no SLICES assignment in %s" % path)


def allowlisted(path: Path) -> set[str]:
    try:
        text = path.read_text(encoding="utf-8")
    except OSError as exc:
        raise CannotMeasure("cannot read %s: %s" % (path, exc)) from exc
    data = json.loads("\n".join(
        line for line in text.splitlines() if not line.lstrip().startswith("#")
    ))
    if not isinstance(data, list) or not all(isinstance(x, str) for x in data):
        raise CannotMeasure("%s must be a JSON array of test filenames" % path)
    return set(data)


def check(repo: Path = REPO) -> int:
    """0 clean; 2 coverage hole / stale allowlist; 3 predicate unavailable."""
    scripts = repo / "scripts"
    tests = repo / "backend" / "tests"
    try:
        slices = slice_globs(scripts / "suite-gate.py")
        allow = allowlisted(scripts / "slice_coverage_allow.json")
        names = sorted(p.name for p in tests.glob("test_*.py"))
        if not names:
            raise CannotMeasure("no test_*.py under %s" % tests)
    except CannotMeasure as exc:
        print("slice-coverage: CANNOT-MEASURE - %s" % exc, file=sys.stderr)
        return 3

    covered = {
        p.name
        for patterns in slices.values()
        for pattern in patterns
        for p in tests.glob(pattern)
    }
    uncovered = [n for n in names if n not in covered and n not in allow]
    stale = sorted(n for n in allow if n not in names)
    known = sum(1 for n in names if n not in covered and n in allow)
    if not uncovered and not stale:
        print("slice-coverage: %d test file(s), %d slice(s), %d known gap(s) of %d "
              "named in the allowlist; 0 new holes"
              % (len(names), len(slices), known, len(names)))
        return 0
    for n in uncovered:
        print("slice-coverage: UNCOVERED backend/tests/%s" % n, file=sys.stderr)
    for n in stale:
        print("slice-coverage: STALE ALLOWLIST backend/tests/%s (file absent)" % n,
              file=sys.stderr)
    print("slice-coverage: %d NEW hole(s) of %d (%d known gaps allowlisted); "
          "%d stale allowlist entry(ies). Name a slice glob or justify the file in "
          "scripts/slice_coverage_allow.json."
          % (len(uncovered), len(names), known, len(stale)), file=sys.stderr)
    return 2


def selftest() -> int:
    """Four arms over a scratch tree: clean, hole, allowlist, broken registry."""
    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        (root / "scripts").mkdir()
        (root / "backend" / "tests").mkdir(parents=True)
        gate = root / "scripts" / "suite-gate.py"
        allow = root / "scripts" / "slice_coverage_allow.json"
        gate.write_text("SLICES = {'x': ['test_covered_*.py']}\n", encoding="utf-8")
        allow.write_text("# justified by name\n[]\n", encoding="utf-8")
        (root / "backend" / "tests" / "test_covered_one.py").write_text("", encoding="utf-8")
        assert check(root) == 0
        (root / "backend" / "tests" / "test_new_thing.py").write_text("", encoding="utf-8")
        assert check(root) == 2
        allow.write_text('# test_new_thing.py: justified, reason stated\n'
                         '["test_new_thing.py"]\n', encoding="utf-8")
        assert check(root) == 0
        gate.write_text("SLICES = 3\n", encoding="utf-8")
        assert check(root) == 3
    print("slice-coverage: selftest 4 arms PASS")
    return 0


if __name__ == "__main__":
    ap = argparse.ArgumentParser(add_help=True)
    ap.add_argument("--selftest", action="store_true",
                    help="run the four scratch-tree arms, no suite")
    args = ap.parse_args()
    raise SystemExit(selftest() if args.selftest else check())
