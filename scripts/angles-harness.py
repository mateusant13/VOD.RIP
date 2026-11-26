"""Run every angle row: the command must satisfy its expectation and the
false-green arm must not. A row that cannot be measured is never PASS.
"""
from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
import tempfile
import time
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
DEFAULT_FILE = REPO / "harness" / "angles.tsv"
HEADER = ("feature", "angle", "cmd", "expect", "neg", "note", "tier")
TIERS = ("offline", "server")
VERDICTS = ("PASS", "FAIL", "CANNOT-MEASURE")


class BadExpect(ValueError):
    pass


def parse_expect(spec: str) -> tuple[int | None, re.Pattern[str] | None]:
    """Return (rc, regex); rc None means 'any', regex-only implies rc 0."""
    if not spec.strip():
        raise BadExpect("empty expect")
    rc: int | None = None
    regex: re.Pattern[str] | None = None
    parts = spec.split(";")
    if len(parts) > 2:
        raise BadExpect("too many expect clauses")
    for part in parts:
        if part.startswith("rc="):
            if rc is not None or not part[3:].lstrip("-").isdigit():
                raise BadExpect(f"bad rc clause: {part}")
            rc = int(part[3:])
        elif part.startswith("out~="):
            if regex is not None:
                raise BadExpect(f"duplicate out clause: {part}")
            try:
                regex = re.compile(part[5:])
            except re.error as exc:
                raise BadExpect(f"bad regex: {exc}") from exc
        else:
            raise BadExpect(f"unknown expect clause: {part}")
    if rc is None and regex is None:
        raise BadExpect("expect has no clauses")
    if regex is not None and rc is None:
        rc = 0  # out~=REGEX implies a clean run
    return rc, regex


def read_rows(path: Path) -> list[dict[str, str]]:
    rows = []
    for line in path.read_text(encoding="utf-8").splitlines():
        if not line.strip() or line.startswith("#"):
            continue
        fields = line.split("\t")
        if len(fields) < len(HEADER):
            fields += [""] * (len(HEADER) - len(fields))
        row = dict(zip(HEADER, fields[: len(HEADER)]))
        if not row["tier"]:
            row["tier"] = "offline"
        row["id"] = f"{row['feature']}/{row['angle']}"
        rows.append(row)
    return rows


def satisfies(out: str, rc: int, rc_want: int | None, regex: re.Pattern[str] | None) -> bool:
    return (rc_want is None or rc == rc_want) and (regex is None or bool(regex.search(out)))


def run_one(command: str, timeout: float) -> tuple[str, int, float]:
    started = time.monotonic()
    try:
        proc = subprocess.run(
            command,
            shell=True,
            cwd=REPO,
            capture_output=True,
            text=True,
            errors="replace",
            timeout=timeout,
        )
        out, rc = (proc.stdout or "") + (proc.stderr or ""), proc.returncode
        out = out.strip()
    except subprocess.TimeoutExpired as exc:
        out = ""
        for stream in (exc.stdout, exc.stderr):
            if stream:
                out += stream.decode("utf-8", "replace") if isinstance(stream, bytes) else stream
        rc = 124
    return out, rc, time.monotonic() - started
def judge_row(row: dict[str, str], timeout: float) -> dict[str, object]:
    spec = row["expect"].strip()
    if row["tier"] not in TIERS:
        return _row(row, "CANNOT-MEASURE", f"unknown tier: {row['tier']!r}", 0.0)
    if spec == "CANNOT-MEASURE":
        return _row(row, "CANNOT-MEASURE", f"declared CANNOT-MEASURE: {row['note'][:120]}", 0.0)
    try:
        rc_want, regex = parse_expect(spec)
    except BadExpect as exc:
        return _row(row, "CANNOT-MEASURE", f"unknown expect syntax: {exc}", 0.0)
    if not row["cmd"].strip():
        return _row(row, "CANNOT-MEASURE", "empty cmd", 0.0)
    if not row["neg"].strip():
        return _row(row, "CANNOT-MEASURE", "empty neg", 0.0)

    out, rc, elapsed = run_one(row["cmd"], timeout)
    if rc == 4 and "CANNOT-MEASURE" in out:
        return _row(row, "CANNOT-MEASURE", out.splitlines()[0][:180], elapsed)
    if rc == 124:
        # A timeout is NOT a product verdict: measured 2026-11-26, the same row
        # answered in 0.5 s on a quiet box and timed out while a foreign lane held
        # the CPU, and the gate then reported a red about the PRODUCT. A starved
        # probe measures the queue, so it refuses by name.
        return _row(row, "CANNOT-MEASURE",
                    f"probe TIMEOUT after {timeout:g}s (load, not a product verdict)", elapsed)
    if not satisfies(out, rc, rc_want, regex):
        return _row(row, "FAIL", f"cmd rc={rc} expected {spec}; out={out[:120]}", elapsed)

    neg_out, neg_rc, neg_elapsed = run_one(row["neg"], timeout)
    elapsed += neg_elapsed
    if neg_rc == 124:
        return _row(row, "CANNOT-MEASURE",
                    f"neg probe TIMEOUT after {timeout:g}s (load, not a product verdict)", elapsed)
    if neg_rc == 4 and "CANNOT-MEASURE" in neg_out:
        return _row(row, "CANNOT-MEASURE", f"neg {neg_out.splitlines()[0][:180]}", elapsed)
    if satisfies(neg_out, neg_rc, rc_want, regex):
        return _row(row, "FAIL", f"FALSE-GREEN neg satisfied {spec}; rc={neg_rc}", elapsed)
    return _row(row, "PASS", f"cmd rc={rc}; neg rc={neg_rc}", elapsed)


def _row(row: dict[str, str], verdict: str, detail: str, seconds: float) -> dict[str, object]:
    return {
        "feature": row["feature"],
        "angle": row["angle"],
        "verdict": verdict,
        "detail": detail,
        "s": round(seconds, 2),
    }


def judge_rows(rows: list[dict[str, str]], timeout: float) -> dict[str, object]:
    judged = [judge_row(row, timeout) for row in rows]
    counts = {name: sum(1 for item in judged if item["verdict"] == name) for name in VERDICTS}
    rc = 2 if counts["FAIL"] else (3 if counts["CANNOT-MEASURE"] else 0)
    return {"rc": rc, "rows": judged, "counts": counts}


def selfcheck() -> int:
    good = 'py -3 -c "print(42)"'
    bad = 'py -3 -c "import sys;sys.exit(7)"'
    with tempfile.TemporaryDirectory(prefix="angles-harness-") as tmp:
        path = Path(tmp) / "angles.tsv"
        rows = [
            ("ok", "A1", good, "rc=0;out~=42", bad, "right expectation"),
            ("ok", "A2", bad, "rc=0", bad, "wrong expectation"),
            ("ok", "A3", "", "rc=0", bad, "empty cmd"),
            ("ok", "A4", good, "rc=0", good, "passing neg arm"),
            ("ok", "A5", good, "BOGUS", bad, "unknown syntax"),
            ("ok", "A6", 'py -3 -c "print(EXECUTED-CANNOT)"', "CANNOT-MEASURE", bad, "declared cannot"),
            ("ok", "A7", good, "rc=0;out~=NOPE", bad, "regex mismatch"),
            ("ok", "A8", good, "rc=0", bad, "bad tier", "bogus"),
            ("ok", "A9", 'py -3 -c "print(\'CANNOT-MEASURE no server at http://127.0.0.1:1\');raise SystemExit(4)"', "rc=0", bad, "probe cannot measure"),
        ]
        path.write_text(
            "\n".join("\t".join(row) for row in rows) + "\n", encoding="utf-8"
        )
        result = judge_rows(read_rows(path), 10.0)
    by_angle = {item["angle"]: item for item in result["rows"]}
    assert by_angle["A1"]["verdict"] == "PASS", by_angle["A1"]
    assert by_angle["A2"]["verdict"] == "FAIL", by_angle["A2"]
    assert by_angle["A3"]["verdict"] == "CANNOT-MEASURE", by_angle["A3"]
    assert by_angle["A4"]["verdict"] == "FAIL" and "FALSE-GREEN" in by_angle["A4"]["detail"], by_angle["A4"]
    assert by_angle["A5"]["verdict"] == "CANNOT-MEASURE", by_angle["A5"]
    assert by_angle["A6"]["verdict"] == "CANNOT-MEASURE" and "EXECUTED-CANNOT" not in by_angle["A6"]["detail"], by_angle["A6"]
    assert by_angle["A7"]["verdict"] == "FAIL", by_angle["A7"]
    assert by_angle["A8"]["verdict"] == "CANNOT-MEASURE", by_angle["A8"]
    assert by_angle["A9"]["verdict"] == "CANNOT-MEASURE" and "no server" in by_angle["A9"]["detail"], by_angle["A9"]
    assert result["rc"] == 2, result["counts"]

    # No combination maps to PASS unless cmd satisfied AND neg did not.
    truth = []
    for cmd, neg, label in ((good, bad, "01"), (good, good, "00"), (bad, bad, "11"), (bad, good, "10")):
        truth.append(("truth", label, cmd, "rc=0", neg, "truth table"))
    with tempfile.TemporaryDirectory(prefix="angles-harness-truth-") as tmp:
        path = Path(tmp) / "truth.tsv"
        path.write_text("\n".join("\t".join(row) for row in truth) + "\n", encoding="utf-8")
        table = judge_rows(read_rows(path), 10.0)
    verdicts = {item["angle"]: item["verdict"] for item in table["rows"]}
    assert verdicts == {"01": "PASS", "00": "FAIL", "11": "FAIL", "10": "FAIL"}, verdicts
    assert sum(v == "PASS" for v in verdicts.values()) == 1, verdicts
    print("angles-harness selfcheck: ok")
    return 0


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--file", default=str(DEFAULT_FILE))
    ap.add_argument("--only", default="", help="filter on feature/angle substring")
    ap.add_argument("--tier", choices=("all", *TIERS), default="all")
    ap.add_argument("--timeout", type=float, default=10.0)
    ap.add_argument("--json", action="store_true")
    ap.add_argument("--selfcheck", action="store_true")
    args = ap.parse_args(argv)
    if args.selfcheck:
        return selfcheck()
    rows = read_rows(Path(args.file))
    if args.only:
        rows = [row for row in rows if args.only.lower() in row["id"].lower()]
    if args.tier != "all":
        rows = [row for row in rows if row["tier"] == args.tier]
    result = judge_rows(rows, args.timeout)
    if args.json:
        print(json.dumps(result))
    else:
        print("VERDICT          feature/angle            s  detail")
        for item in result["rows"]:
            print(f"{item['verdict']:<16} {item['feature']}/{item['angle']:<22} {item['s']:>6.2f}  {item['detail']}")
        print("counts: " + " ".join(f"{k}={v}" for k, v in result["counts"].items()))
    return int(result["rc"])


if __name__ == "__main__":
    raise SystemExit(main())
