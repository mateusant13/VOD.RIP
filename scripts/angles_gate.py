"""Static honesty gate for `harness/angulos.tsv`.

Why this exists: the table measured 2026-11-26 held 4 032 rows — 168 discovered
route strings times 24 angles — and EVERY row read `VERDICT: PASS` while `cmd`,
`expect` and `neg` were empty. A PASS whose falsifier is the literal string
"VERDICT: PASS" cannot go red, so the matrix was 4 032 rows of documentation and
zero measurements, and 600 of the rows cited `tmp/...` paths that gitignored tmp/
can never reproduce on another checkout.

This gate refuses that shape instead of trusting a stored verdict:

- a PASS row is DERIVED, never written: it exists only when `cmd`, `expect` and
  `neg` are all non-empty and `expect` uses real instrument syntax — `rc=N`,
  `out~=REGEX`, or a literal of at least 8 chars, which is the SAME predicate the
  project-harness runner uses (`expect in out`), so a row cannot be green in one
  runner and red in the other;
- every other row must be a HOLE whose `note` starts with `missing: ` and names
  the absent artifact — an empty row is a lie, a named hole is a measurement;
- no row may cite `tmp/` (another checkout's path is not a falsifier here);
- every row's `feature` id must exist in `harness/features.json` (the curated
  capability axis), so an invented axis cannot hide inside the table;
- `revival/VALIDATION.md` may not carry a `# FILL` / `# UNMEASURED` placeholder.

    py -3 scripts/angles_gate.py              # rc 0 honest table, 2 refused
    py -3 scripts/angles_gate.py --holes      # the rows a future agent must fill
    py -3 scripts/angles_gate.py --selfcheck  # four refusals on synthetic tables
    py -3 scripts/angles_gate.py --json

Exit codes: 0 every check holds; 2 a refusal (offending rows are printed);
3 the table or its inputs could not be judged (missing file, empty table,
unreadable axis) — absent input is never a pass.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sys
import tempfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DEFAULT_TABLE = os.path.join(ROOT, "harness", "angulos.tsv")
DEFAULT_AXIS = os.path.join(ROOT, "harness", "features.json")
DEFAULT_VALIDATION = os.path.join(ROOT, "revival", "VALIDATION.md")

COLS = ("feature", "angle", "cmd", "expect", "neg", "note")
ANGLE_NAMES = {
    "A1": "happy-path", "A2": "known-answer", "A3": "steady-state-decay",
    "A4": "pause-resume", "A5": "freeze-then-thaw", "A6": "repeated-toggle",
    "A7": "seek-jump", "A8": "source-switch", "A9": "stale-cache",
    "A10": "slow-producer", "A11": "absent-dependency", "A12": "concurrent-consumer",
    "A13": "restart-recovery", "A14": "config-change", "A15": "language-locale",
    "A16": "resource-ceiling", "A17": "silent-failure", "A18": "mock-vs-real",
    "A19": "dead-unwired-branch", "A20": "doc-vs-code", "A21": "data-growth",
    "A22": "error-path-degradation", "A23": "idempotency-ordering",
    "A24": "owner-surface-parity",
}
REFUSALS = ("tmp-provenance", "pass-without-falsifier", "unknown-feature",
            "validation-fill", "malformed-row", "verdict-as-expect",
            "falsifier-cites-no-file")
PLACEHOLDERS = ("# FILL", "# UNMEASURED")
# A real instrument predicate. "VERDICT: PASS" is the string this gate exists to
# refuse, and a bare substring would pass on a crash log — so a literal must be at
# least LITERAL_MIN chars and is the SAME predicate the skill's `harness_run.matches()` uses
# (`expect in out`), which keeps the two runners from disagreeing about a row.
LITERAL_MIN = 8
EXPECT_RE = re.compile(
    r"^(?:rc=-?\d+(?:;out[~!]?=.*)?|out[~!]?=.{" + str(LITERAL_MIN) + r",}|.{"
    + str(LITERAL_MIN) + r",})$", re.S)
# The old table's stored verdict, used as the thing a command had to print. It is
# >= LITERAL_MIN chars, so EXPECT_RE alone accepts it, and a row carrying it turned
# green while its neg exited 7 (`backend/tests/test_angles_gate.py:109`). A verdict
# is not an instrument reading: the gate names the defect instead of matching it.
VERDICT_STRING_RE = re.compile(r"^VERDICT\s*:\s*\w+$", re.I)
HOLE_PREFIX = "missing:"
ROUTE_RE = re.compile(r"^/[a-z]")


class Refusal(dict):
    """A refusal row: code, where, detail."""


def _refuse(code: str, where: str, detail: str) -> dict:
    return {"code": code, "where": where, "detail": detail}


def read_rows(path: str) -> list[dict]:
    """Tab-separated rows; `#` lines and blanks are header/comments.

    The real header is a plain `feature\\tangle\\t...` line, not a `#` one:
    the skill's `harness_run.read_matrix` consumes the first non-`#` line as its header and
    raises when it is missing, and `harness_init --check` skips a `feature` cell
    the same way. A `#`-prefixed header would be consumed as a data row there.
    """
    rows: list[dict] = []
    with open(path, encoding="utf-8-sig") as fh:
        for lineno, line in enumerate(fh, 1):
            line = line.rstrip("\r\n")
            if not line.strip() or line.lstrip().startswith("#"):
                continue
            parts = line.split("\t")
            if parts[0].strip().lower() == "feature":
                continue
            parts += [""] * (len(COLS) - len(parts))
            row = dict(zip(COLS, [p.strip() for p in parts[: len(COLS)]]))
            row["lineno"] = lineno
            rows.append(row)
    return rows


def load_axis(path: str) -> tuple[list[str], list[str]]:
    """Capability ids from the curated axis, plus what is wrong with the axis."""
    problems: list[str] = []
    try:
        with open(path, encoding="utf-8-sig") as fh:
            doc = json.load(fh)
    except (OSError, ValueError) as exc:
        return [], [f"axis unreadable: {type(exc).__name__}: {exc}"]
    caps = doc.get("capabilities")
    if not isinstance(caps, list) or not caps:
        return [], ["axis has no capabilities list"]
    ids: list[str] = []
    for cap in caps:
        if not isinstance(cap, dict):
            problems.append("axis capability is not an object")
            continue
        ident = str(cap.get("id") or "").strip()
        if not ident:
            problems.append("axis capability without an id")
            continue
        if ROUTE_RE.match(ident):
            # The old axis was route strings: 168 of them, so "PASS per route"
            # became "the route is registered", not "the capability works".
            problems.append(f"axis id is a route, not a capability: {ident}")
        ids.append(ident)
    dupes = sorted({i for i in ids if ids.count(i) > 1})
    if dupes:
        problems.append(f"duplicate axis ids: {', '.join(dupes)}")
    return ids, problems


def has_tmp(text: str) -> bool:
    return bool(re.search(r"(?:^|[\s(;=])tmp/", text))


# A `neg` that names a file nobody has is not a falsifier: it exits non-zero for
# the wrong reason ("No test files found"), and the gate used to accept it because
# it only ever looked at the shape of `expect`. MEASURED 2026-11-28: two rows of
# harness/angulos.tsv (fragment-in-flight, A17 and A3) cited
# `src/components/LivePlayerPopupGuardMissing.test.tsx`, which exists in no ref.
# Only tokens that carry a path separator are judged: a bare `x.py` in a fixture is
# not a path claim, and `node_modules/**` is gitignored (absent in a fresh worktree).
FILE_TOKEN_RE = re.compile(
    r"(?<![\w/.-])((?:[\w.-]+/)+[\w.-]+\.(?:py|tsx|ts|mjs|cjs|js|json|md|toml|sql))")


def missing_files(text: str) -> list[str]:
    """Path-shaped tokens in a command that resolve to no file in this checkout."""
    out = []
    for token in FILE_TOKEN_RE.findall(text):
        if token.startswith("node_modules/"):
            continue
        if os.path.exists(os.path.join(ROOT, token)):
            continue
        out.append(token)
    return out


def classify(row: dict) -> tuple[str, str]:
    """(PASS | HOLE | malformed, why) — derived, never stored."""
    cmd, expect, neg, note = row["cmd"], row["expect"], row["neg"], row["note"]
    if not cmd:
        if expect or neg:
            return "malformed", "empty cmd but expect/neg present"
        if not note.startswith(HOLE_PREFIX):
            return "malformed", f"empty cmd and note does not start with {HOLE_PREFIX!r}"
        return "HOLE", note
    if not note.startswith(HOLE_PREFIX) and not expect:
        return "malformed", "cmd without expect"
    if not note.startswith(HOLE_PREFIX) and not neg:
        return "malformed", "cmd without neg"
    if not expect:
        return "HOLE", note
    if not neg:
        return "HOLE", note
    if VERDICT_STRING_RE.match(expect.strip()):
        return "malformed", f"expect is a verdict string, not an instrument: {expect[:40]!r}"
    if not EXPECT_RE.match(expect):
        return "malformed", f"expect is not instrument syntax: {expect[:40]!r}"
    if note.startswith(HOLE_PREFIX):
        return "malformed", "cmd present but note still declares a hole"
    return "PASS", ""


def check_table(rows: list[dict], ids: list[str]) -> list[dict]:
    refusals: list[dict] = []
    known = set(ids)
    for row in rows:
        where = f"line {row['lineno']} ({row['feature']}/{row['angle']})"
        for name in COLS:
            if has_tmp(row[name]):
                refusals.append(_refuse("tmp-provenance", where,
                                         f"{name} cites tmp/: {row[name][:60]}"))  # impl-gate: allow-SILENT-TRUNCATION — excerpt inside a refusal that already names the cell; the full row stays in the table
                break
        for name in ("cmd", "neg"):
            for missing in missing_files(row[name]):
                refusals.append(_refuse(
                    "falsifier-cites-no-file", where,
                    f"{name} cites {missing}, which exists in no ref"))
        if row["feature"] not in known:
            refusals.append(_refuse("unknown-feature", where,
                                     f"{row['feature']!r} is not in the capability axis"))
        verdict, why = classify(row)
        if verdict != "malformed":
            continue
        # A command with no `expect` cannot fail, and a green with no `neg` cannot
        # be told from a broken product: that is the old table's defect exactly.
        if why.startswith("cmd without"):
            code = "pass-without-falsifier"
        elif why.startswith("expect is a verdict string"):
            code = "verdict-as-expect"
        else:
            code = "malformed-row"
        refusals.append(_refuse(code, where, why))
    return refusals


def check_axis_coverage(rows: list[dict], ids: list[str]) -> list[dict]:
    """Every capability needs every angle class, and A3 must exist per capability."""
    refusals: list[dict] = []
    seen: dict[str, set] = {}
    classes: set[str] = set()
    for row in rows:
        code = row["angle"].split("-")[0]
        classes.add(code)
        seen.setdefault(row["feature"], set()).add(code)
    for ident in ids:
        if ident not in seen:
            refusals.append(_refuse("unknown-feature", f"axis {ident}",
                                     "capability has no angle rows"))
            continue
        if "A3" not in seen[ident]:
            refusals.append(_refuse("malformed-row", f"axis {ident}",
                                     "capability has no A3 steady-state-decay row"))
    for code in ANGLE_NAMES:
        if code not in classes:
            refusals.append(_refuse("malformed-row", "table",
                                     f"angle class {code} never appears"))
    unknown = sorted(c for c in classes if c not in ANGLE_NAMES)
    for code in unknown:
        refusals.append(_refuse("malformed-row", "table", f"unknown angle class {code}"))
    return refusals


def check_validation(path: str) -> list[dict]:
    try:
        with open(path, encoding="utf-8-sig") as fh:
            text = fh.read()
    except OSError as exc:
        return [_refuse("validation-fill", path, f"{type(exc).__name__}: {exc}")]
    found = [p for p in PLACEHOLDERS if p in text]
    if found:
        return [_refuse("validation-fill", path, f"placeholder {', '.join(found)}")]
    body = [ln for ln in text.splitlines()
            if ln.startswith("|") and not ln.startswith("|---") and " ID " not in ln]
    if not body:
        return [_refuse("validation-fill", path, "no contract rows")]
    return []


def check(table: str, axis: str, validation: str) -> tuple[int, dict]:
    ids, axis_problems = load_axis(axis)
    if axis_problems:
        return 3, {"verdict": "CANNOT-JUDGE", "problems": axis_problems, "refusals": []}
    try:
        rows = read_rows(table)
    except OSError as exc:
        return 3, {"verdict": "CANNOT-JUDGE", "refusals": [],
                   "problems": [f"table unreadable: {type(exc).__name__}: {exc}"]}
    if not rows:
        return 3, {"verdict": "CANNOT-JUDGE", "refusals": [],
                   "problems": ["table has no rows"]}

    refusals = (check_table(rows, ids) + check_axis_coverage(rows, ids)
                + check_validation(validation))
    verdicts = [classify(row)[0] for row in rows]
    summary = {
        "rows": len(rows),
        "pass": verdicts.count("PASS"),
        "hole": verdicts.count("HOLE"),
        "malformed": verdicts.count("malformed"),
        "capabilities": len(ids),
        "angle_classes": len({row["angle"].split("-")[0] for row in rows}),
    }
    return (2 if refusals else 0), {
        "verdict": "REFUSED" if refusals else "PASS",
        "summary": summary,
        "refusals": refusals,
        "problems": [],
    }


def holes(rows: list[dict]) -> list[str]:
    """The rows a future agent must fill, one line each, with the missing artifact."""
    return [f"{row['feature']}\t{row['angle']}\t{row['note']}"
            for row in rows if classify(row)[0] == "HOLE"]


def report(rc: int, payload: dict) -> None:
    summary = payload.get("summary") or {}
    print(f"angles-gate: {payload['verdict']} rows={summary.get('rows', 0)} "
          f"pass={summary.get('pass', 0)} hole={summary.get('hole', 0)} "
          f"malformed={summary.get('malformed', 0)} "
          f"capabilities={summary.get('capabilities', 0)} "
          f"angles={summary.get('angle_classes', 0)}")
    for problem in payload.get("problems") or []:
        print(f"  cannot-judge: {problem}")
    for item in payload.get("refusals") or []:
        print(f"  REFUSED {item['code']}: {item['where']}: {item['detail']}")


def _write(path: str, rows: list[list[str]], header: bool = False) -> str:
    with open(path, "w", encoding="utf-8", newline="\n") as fh:
        if header:
            fh.write("\t".join(COLS) + "\n")
        for row in rows:
            fh.write("\t".join(row) + "\n")
    return path


def selfcheck() -> int:
    """Four refusals, each on a table that differs from the clean one by one defect."""
    ids = ["boot", "download"]
    clean = [["boot", "A1-happy-path", "curl -s http://h/api/health", "rc=0;out~=200",
              "curl -s http://h/api/health/nope", "real arm"],
             ["download", "A1-happy-path", "py -3 -m pytest x.py -q", "out~=10 passed",
              "py -3 -m pytest x.py -q -k __none__", "pool test"]]
    # Every angle class must appear, so the clean fixture carries all of them as
    # holes (that is what the real table does: 285 holes for 336 rows).
    for cap in ids:
        for code, name in ANGLE_NAMES.items():
            if code != "A1":
                clean.append([cap, f"{code}-{name}", "", "", "",
                              "missing: fixture hole"])
    with tempfile.TemporaryDirectory(prefix="angles-gate-") as tmp:
        axis = os.path.join(tmp, "features.json")
        with open(axis, "w", encoding="utf-8", newline="\n") as fh:
            json.dump({"capabilities": [{"id": i} for i in ids]}, fh)
        validation = os.path.join(tmp, "VALIDATION.md")
        with open(validation, "w", encoding="utf-8", newline="\n") as fh:
            fh.write("| ID | Surface |\n|---|---|\n| VAL-01 | boots |\n")

        def judged(rows: list[list[str]], fill: bool = False) -> tuple[int, dict]:
            table = _write(os.path.join(tmp, "angulos.tsv"), rows)
            if fill:
                with open(validation, "a", encoding="utf-8", newline="\n") as fh:
                    fh.write("| VAL-02 | # FILL |\n")
            else:
                with open(validation, "w", encoding="utf-8", newline="\n") as fh:
                    fh.write("| ID | Surface |\n|---|---|\n| VAL-01 | boots |\n")
            return check(table, axis, validation)

        rc, payload = judged(clean)
        assert rc == 0, payload
        assert payload["summary"] == {"rows": 48, "pass": 2, "hole": 46, "malformed": 0,
                                     "capabilities": 2, "angle_classes": 24}, payload["summary"]

        # 1. tmp provenance: a green citing another checkout's path is unreproducible.
        rows = [list(r) for r in clean]
        rows[0][5] = "from tmp/wt_head/backend/app.py:12"
        rc, payload = judged(rows)
        codes = {i["code"] for i in payload["refusals"]}
        assert rc == 2 and "tmp-provenance" in codes, (rc, codes)

        # 2. PASS without a falsifier: the old table's exact shape.
        rows = [list(r) for r in clean]
        rows.append(["boot", "A2-known-answer", 'py -3 -c "print(1)"', "", "",
                     "VERDICT: PASS"])
        rc, payload = judged(rows)
        codes = {i["code"] for i in payload["refusals"]}
        assert rc == 2 and codes == {"pass-without-falsifier"}, (rc, codes)
        assert payload["summary"]["pass"] == 2, payload["summary"]
        # An empty command that stores a verdict is malformed, not a hole: the row
        # keeps a claim but names no artifact.
        rc2, payload2 = judged([["boot", "A1-happy-path", "", "VERDICT: PASS", "", "n"]])
        assert rc2 == 2 and payload2["summary"]["pass"] == 0, payload2["summary"]
        assert "malformed-row" in {i["code"] for i in payload2["refusals"]}, payload2

        # 3. unknown feature: an invented axis id.
        rows = [list(r) for r in clean] + [["/api/not-a-capability", "A1-happy-path",
                                            "", "", "", "missing: nothing"]]
        rows[-1][2:5] = ["curl -s http://h", "rc=0;out~=200", "curl -s http://h/nope"]
        rows[-1][5] = "route-shaped id"
        rc, payload = judged(rows)
        codes = {i["code"] for i in payload["refusals"]}
        assert rc == 2 and "unknown-feature" in codes, (rc, codes)

        # 4. validation placeholder: a contract row that promises nothing.
        rc, payload = judged(clean, fill=True)
        codes = {i["code"] for i in payload["refusals"]}
        assert rc == 2 and "validation-fill" in codes, (rc, codes)

        # 5b. a falsifier that cites a file nobody has: the row would exit non-zero
        # for "No test files found", not for the defect it claims to prove.
        rows = [list(r) for r in clean]
        rows[0][4] = ("node npx run src/components/GhostGuardMissing.test.tsx")
        rc, payload = judged(rows)
        codes = {i["code"] for i in payload["refusals"]}
        assert rc == 2 and "falsifier-cites-no-file" in codes, (rc, codes)
        # ... and the same row with a file this checkout HAS stays clean.
        rows[0][4] = "py -3 scripts/angles_gate.py --selfcheck"
        rc, payload = judged(rows)
        assert rc == 0, payload

        # 5. verdict used as a predicate: the old table's stored string, which is
        # >= LITERAL_MIN chars and would otherwise match its own output.
        rows = [list(r) for r in clean]
        rows[0][3] = "VERDICT: PASS"
        rc, payload = judged(rows)
        codes = {i["code"] for i in payload["refusals"]}
        assert rc == 2 and codes == {"verdict-as-expect"}, (rc, codes)
        assert payload["summary"]["pass"] == 1, payload["summary"]

    print(f"angles-gate selfcheck: ok ({len(REFUSALS)} refusal code(s) proven, "
          f"{len(ANGLE_NAMES)} angle classes)")
    return 0


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--file", default=DEFAULT_TABLE)
    ap.add_argument("--features", default=DEFAULT_AXIS)
    ap.add_argument("--validation", default=DEFAULT_VALIDATION)
    ap.add_argument("--holes", action="store_true", help="list HOLE rows with their missing artifact")
    ap.add_argument("--json", action="store_true")
    ap.add_argument("--selfcheck", action="store_true")
    args = ap.parse_args(argv)

    if args.selfcheck:
        return selfcheck()

    if args.holes:
        try:
            for line in holes(read_rows(args.file)):
                print(line)
        except OSError as exc:
            # A closed pipe (`| head`) is not a verdict failure; EPIPE also reaches
            # here as OSError on Windows.
            if getattr(exc, "errno", None) in (22, 32) or isinstance(exc, BrokenPipeError):
                return 0
            print(f"angles-gate: CANNOT-JUDGE — {type(exc).__name__}: {exc}")
            return 3
        return 0

    rc, payload = check(args.file, args.features, args.validation)
    if args.json:
        print(json.dumps(payload, indent=1))
    else:
        report(rc, payload)
    return rc


if __name__ == "__main__":
    sys.exit(main())
