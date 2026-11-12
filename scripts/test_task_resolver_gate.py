#!/usr/bin/env python3
"""Controls for scripts/task-resolver-gate.py.

Every arm states what it predicts BEFORE it runs, and the arm fails if the
prediction does not hold. The point is not "the gate exits 0 on a good receipt"
- that is the easy half. The point is that each refusal is attributable to the
assertion it names:

  * the positive arm proves the checker can say PASS;
  * each negative arm breaks exactly ONE predicate and demands the matching
    `code=` at rc=1 - a crash, an import error or a usage error is NO-VERDICT,
    not a fired guard;
  * the legacy arm proves the fleet-gate reading rule is DATED, not vacuous -
    the same receipt that is refused at 2026-10-25 is accepted at 2026-10-24;
  * the restoration arm proves `--allow-open` reopens exactly what it claims;
  * the artifact mutation/revert arm flips one character of the judged receipt,
    demands EXPECTED-RED, then restores the exact bytes and demands PASS;
  * the guard mutation arm deletes ONE branch of the checker in a temp copy and
    proves the corresponding negative arm goes wrongly green - i.e. the arm
    depends on that branch - while the real file stays byte-identical.

Run:
    py -3 scripts/test_task_resolver_gate.py            # prints every arm, rc 0/1
    py -3 -m pytest scripts/test_task_resolver_gate.py -q

No new dependencies; stdlib only.
"""

from __future__ import annotations

import hashlib
import json
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
REPO = HERE.parent
sys.path.insert(0, str(HERE / "lib"))
# The gate is a console program: it goes through the one hidden launcher so a
# run from an agent shell paints no window.
from hidden_exec import run as hidden_run  # noqa: E402
GATE = HERE / "task-resolver-gate.py"

VALID_RECEIPT = """# Receipt - fixture lane

date: 2026-10-25
task: FIXTURE-1
lane: fixture-lane

## Fleet gate

performance-gate: GREEN
  reasons:
    - commit-pct=63.3 < amber 80.0
    - available-memory-pct=43.6 > amber 15.0
  leases: heavy=0/1 light=0/3

## Acceptance

| id | class | claim | gate | control | verdict |
| --- | --- | --- | --- | --- | --- |
| A-1 | MECHANICAL | the checker reads a real gate file | `py -3 scripts/ok.py` | drop the gate file -> EXPECTED-RED GATE-NOT-EXECUTABLE | PASS |
| A-2 | JUDGMENT | a prose judgement with evidence | runs/TC-fixture.md section 3 | a counterexample in the same section refutes it | PASS |

## SELF-AUDIT
7. gate-doubt:
   - verde-de-verdade: the fixture satisfies every required predicate
   - falta-no-gate: a receipt dated before the adoption date
   - gate-melhor: also assert the metric floor, not just its presence
"""


class Arm:
    def __init__(self, name: str, predicted: str):
        self.name = name
        self.predicted = predicted
        self.ok = False
        self.observed = ""

    def verdict(self, ok: bool, observed: str) -> None:
        self.ok = ok
        self.observed = observed


def _sha(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _run(gate: Path, args: list[str], cwd: Path | None = None) -> tuple[int, str]:
    proc = hidden_run(
        [sys.executable, str(gate), *args],
        cwd=str(cwd) if cwd else None,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=120,
    )
    return proc.returncode, (proc.stdout or "") + (proc.stderr or "")


def _fixture(tmp: Path, receipt: str, name: str = "receipt.md") -> Path:
    """A throwaway repo with one real gate file and one receipt in the corpus."""
    (tmp / "scripts").mkdir(parents=True, exist_ok=True)
    (tmp / "scripts" / "ok.py").write_text("# fixture gate file\n", encoding="utf-8")
    target = tmp / "state" / "work" / "FIXTURE-1" / "lane" / name
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(receipt, encoding="utf-8", newline="\n")
    return target


def _expect(arm: Arm, rc: int, out: str, want_rc: int, want_code: str | None) -> None:
    code_hit = want_code is None or want_code in out
    verdict = ("rc=%d" % rc) + ("" if want_code is None else " code~%s" % want_code)
    if rc == want_rc and code_hit:
        arm.verdict(True, verdict)
    else:
        tail = " | ".join(line.strip() for line in out.strip().splitlines()[-3:])
        arm.verdict(False, "%s (wanted rc=%d%s) :: %s" % (verdict, want_rc,
                                                          "" if want_code is None else " " + want_code,
                                                          tail[:400]))


def run_all() -> list[Arm]:
    arms: list[Arm] = []
    gate_sha_before = _sha(GATE)

    # ---------------------------------------------------------------- positive
    arm = Arm("P1 positive: a complete receipt passes", "rc=0, verdict PASS")
    arms.append(arm)
    with tempfile.TemporaryDirectory() as td:
        tmp = Path(td)
        _fixture(tmp, VALID_RECEIPT)
        rc, out = _run(GATE, ["--repo", str(tmp)])
        _expect(arm, rc, out, 0, "PASS")

    # ------------------------------------------------- negative: gate missing
    arm = Arm("N1 negative: MECHANICAL row names no gate file", "rc=1, GATE-NOT-EXECUTABLE")
    arms.append(arm)
    with tempfile.TemporaryDirectory() as td:
        tmp = Path(td)
        _fixture(tmp, VALID_RECEIPT.replace(
            "`py -3 scripts/ok.py`", "nothing executable named here"))
        rc, out = _run(GATE, ["--repo", str(tmp)])
        _expect(arm, rc, out, 1, "GATE-NOT-EXECUTABLE")

    # ------------------------------------------- negative: gate file not real
    arm = Arm("N2 negative: gate names a file that does not exist", "rc=1, GATE-NOT-EXECUTABLE")
    arms.append(arm)
    with tempfile.TemporaryDirectory() as td:
        tmp = Path(td)
        _fixture(tmp, VALID_RECEIPT.replace("scripts/ok.py", "scripts/absent.py"))
        rc, out = _run(GATE, ["--repo", str(tmp)])
        _expect(arm, rc, out, 1, "GATE-NOT-EXECUTABLE")

    # ------------------------------------------------ negative: no EXPECTED-RED
    arm = Arm("N3 negative: control cell names no EXPECTED-RED arm", "rc=1, CONTROL-MISSING")
    arms.append(arm)
    with tempfile.TemporaryDirectory() as td:
        tmp = Path(td)
        _fixture(tmp, VALID_RECEIPT.replace(
            "drop the gate file -> EXPECTED-RED GATE-NOT-EXECUTABLE",
            "drop the gate file -> the row fails"))
        rc, out = _run(GATE, ["--repo", str(tmp)])
        _expect(arm, rc, out, 1, "CONTROL-MISSING")

    # ------------------------------------- negative: no fleet-gate reading, new
    arm = Arm("N4 negative: dated 2026-10-25 with no gate reading", "rc=1, GATE-READING-MISSING")
    arms.append(arm)
    no_reading = "\n".join(
        line for line in VALID_RECEIPT.splitlines()
        if "performance-gate:" not in line and "commit-pct" not in line
        and "available-memory-pct" not in line and "leases:" not in line
        and "  reasons:" not in line)
    with tempfile.TemporaryDirectory() as td:
        tmp = Path(td)
        _fixture(tmp, no_reading)
        rc, out = _run(GATE, ["--repo", str(tmp)])
        _expect(arm, rc, out, 1, "GATE-READING-MISSING")

    # ------------------------------- legacy: same receipt, pre-adoption date
    arm = Arm("N5 dated rule: the same receipt dated 2026-10-24 is legacy, not failed",
              "rc=0, LEGACY-READING note")
    arms.append(arm)
    with tempfile.TemporaryDirectory() as td:
        tmp = Path(td)
        _fixture(tmp, no_reading.replace("date: 2026-10-25", "date: 2026-10-24"))
        rc, out = _run(GATE, ["--repo", str(tmp)])
        _expect(arm, rc, out, 0, "LEGACY-READING")

    # -------------------------------------------- negative: reading w/o metric
    arm = Arm("N6 negative: reading present, no key=value metric", "rc=1, GATE-READING-NO-METRICS")
    arms.append(arm)
    with tempfile.TemporaryDirectory() as td:
        tmp = Path(td)
        # Strip the whole reading body down to the bare status line: `leases:
        # heavy=0/1` would otherwise satisfy the key=value metric predicate.
        _fixture(tmp, VALID_RECEIPT.replace(
            "performance-gate: GREEN\n  reasons:\n    - commit-pct=63.3 < amber 80.0\n"
            "    - available-memory-pct=43.6 > amber 15.0\n  leases: heavy=0/1 light=0/3",
            "performance-gate: GREEN"))
        rc, out = _run(GATE, ["--repo", str(tmp)])
        _expect(arm, rc, out, 1, "GATE-READING-NO-METRICS")

    # ------------------------------------------------ negative: open row, strict
    arm = Arm("N7 negative: UNKNOWN row at closure", "rc=1, ROW-OPEN")
    arms.append(arm)
    with tempfile.TemporaryDirectory() as td:
        tmp = Path(td)
        _fixture(tmp, VALID_RECEIPT.replace(
            "| A-2 | JUDGMENT | a prose judgement with evidence | runs/TC-fixture.md section 3 "
            "| a counterexample in the same section refutes it | PASS |",
            "| A-2 | JUDGMENT | a prose judgement with evidence | runs/TC-fixture.md section 3 "
            "| a counterexample in the same section refutes it | UNKNOWN |"))
        rc, out = _run(GATE, ["--repo", str(tmp)])
        _expect(arm, rc, out, 1, "ROW-OPEN")

    # -------------------------------------- restoration: --allow-open reopens it
    arm = Arm("N8 restoration: --allow-open admits the same open row", "rc=0")
    arms.append(arm)
    with tempfile.TemporaryDirectory() as td:
        tmp = Path(td)
        _fixture(tmp, VALID_RECEIPT.replace("| PASS |", "| UNKNOWN |"))
        rc, out = _run(GATE, ["--repo", str(tmp), "--allow-open"])
        _expect(arm, rc, out, 0, "PASS")

    # ------------------------------------------------ negative: gate-doubt absent
    arm = Arm("N9 negative: SELF-AUDIT without gate-doubt", "rc=1, GATE-DOUBT-MISSING")
    arms.append(arm)
    with tempfile.TemporaryDirectory() as td:
        tmp = Path(td)
        _fixture(tmp, VALID_RECEIPT.replace("7. gate-doubt:", "7. notes:"))
        rc, out = _run(GATE, ["--repo", str(tmp)])
        _expect(arm, rc, out, 1, "GATE-DOUBT-MISSING")

    # ------------------------------------------------------ negative: shallow
    arm = Arm("N10 negative: gate-doubt present, sub-questions missing",
              "rc=1, GATE-DOUBT-SHALLOW")
    arms.append(arm)
    with tempfile.TemporaryDirectory() as td:
        tmp = Path(td)
        _fixture(tmp, VALID_RECEIPT.replace("   - verde-de-verdade: the fixture satisfies every "
                                            "required predicate\n", "")
                 .replace("   - falta-no-gate: a receipt dated before the adoption date\n", ""))
        rc, out = _run(GATE, ["--repo", str(tmp)])
        _expect(arm, rc, out, 1, "GATE-DOUBT-SHALLOW")

    # ------------------------------------------------------- usage: no snapshot
    arm = Arm("U1 usage: --todo without --snapshot", "rc=3")
    arms.append(arm)
    with tempfile.TemporaryDirectory() as td:
        tmp = Path(td)
        rc, out = _run(GATE, ["--repo", str(tmp), "--todo", "x.md"])
        _expect(arm, rc, out, 3, None)

    # ------------------------------------------- dispatch-snapshot: pos + neg
    arm = Arm("D1 dispatch arm: frozen TODO bytes match, then one byte drifts",
              "rc=0 then rc=1 TODO-SNAPSHOT-MISMATCH then rc=0 after exact restore")
    arms.append(arm)
    with tempfile.TemporaryDirectory() as td:
        tmp = Path(td)
        todo = tmp / "todo.md"
        todo.write_bytes(b"# todo\nrow one\n")
        blob = todo.read_bytes()
        snap = tmp / "dispatch-snapshot.json"
        snap.write_text(json.dumps({"todo": {"bytes": len(blob),
                                             "sha256": hashlib.sha256(blob).hexdigest()}}),
                        encoding="utf-8")
        rc1, out1 = _run(GATE, ["--todo", str(todo), "--snapshot", str(snap)])
        todo.write_bytes(blob + b"x")
        rc2, out2 = _run(GATE, ["--todo", str(todo), "--snapshot", str(snap)])
        todo.write_bytes(blob)
        rc3, out3 = _run(GATE, ["--todo", str(todo), "--snapshot", str(snap)])
        good = rc1 == 0 and rc2 == 1 and "TODO-SNAPSHOT-MISMATCH" in out2 and rc3 == 0
        arm.verdict(good, "rc=%d/%d/%d mismatch_seen=%s"
                    % (rc1, rc2, rc3, "TODO-SNAPSHOT-MISMATCH" in out2))

    # ------------------------- artifact mutation / exact-byte revert (M1)
    arm = Arm("M1 mutation of the judged artifact, then exact-byte revert",
              "rc=1 GATE-NOT-EXECUTABLE then rc=0 after restore")
    arms.append(arm)
    with tempfile.TemporaryDirectory() as td:
        tmp = Path(td)
        receipt = _fixture(tmp, VALID_RECEIPT)
        before = receipt.read_bytes()
        # NOT a case flip: Windows resolves `scripts/oK.py` to the same file, so a
        # case mutation would silently stay green and prove nothing.
        mutated = before.replace(b"scripts/ok.py", b"scripts/ok2.py")
        if mutated == before:
            arm.verdict(False, "mutation did not apply")
        else:
            receipt.write_bytes(mutated)
            rc_red, out_red = _run(GATE, ["--repo", str(tmp)])
            receipt.write_bytes(before)
            rc_green, _out_green = _run(GATE, ["--repo", str(tmp)])
            arm.verdict(rc_red == 1 and "GATE-NOT-EXECUTABLE" in out_red and rc_green == 0,
                        "rc=%d/%d restored_sha=%s" % (rc_red, rc_green, _sha(receipt)[:12]))

    # ------------------ guard mutation: one branch removed in a temp copy (M2)
    arm = Arm("M2 guard mutation: deleting the CONTROL-MISSING branch turns N3 green",
              "mutant rc=0 where the real gate rc=1")
    arms.append(arm)
    with tempfile.TemporaryDirectory() as td:
        tmp = Path(td)
        mutant = tmp / "task-resolver-gate.mutant.py"
        source = GATE.read_text(encoding="utf-8")
        needle = 'if "EXPECTED-RED" not in control.upper():'
        if needle not in source:
            arm.verdict(False, "needle for the CONTROL-MISSING branch is gone from the gate")
        else:
            mutant.write_text(source.replace(needle, "if False:  # mutant: branch removed"),
                              encoding="utf-8")
            fixture_dir = tmp / "repo"
            _fixture(fixture_dir, VALID_RECEIPT.replace(
                "drop the gate file -> EXPECTED-RED GATE-NOT-EXECUTABLE",
                "drop the gate file -> the row fails"))
            rc_mutant, out_mutant = _run(mutant, ["--repo", str(fixture_dir)])
            rc_real, _ = _run(GATE, ["--repo", str(fixture_dir)])
            arm.verdict(rc_mutant == 0 and rc_real == 1,
                        "mutant rc=%d (wanted 0), real rc=%d (wanted 1)" % (rc_mutant, rc_real))

    # ------------------- a round-2 receipt (`receipt-r2.md`) is in the corpus too
    # Measured gap 2026-10-25: the corpus globbed `receipt.md` only, so vod-rip's
    # `receipt-r2.md` (written because appending to receipt.md would have invalidated 24
    # settled whole-file digests) was quoted as closure evidence and never opened by this
    # gate. These two arms make the extension falsifiable in both directions.
    arm = Arm("P2 positive: a lane's receipt-r2.md is opened and passes", "rc=0, PASS")
    arms.append(arm)
    with tempfile.TemporaryDirectory() as td:
        tmp = Path(td)
        _fixture(tmp, VALID_RECEIPT, name="receipt-r2.md")
        rc, out = _run(GATE, ["--repo", str(tmp)])
        _expect(arm, rc, out, 0, "PASS")
        arm.verdict(arm.ok and "receipt-r2.md" in out,
                    arm.observed + " | names_receipt_r2=%s" % ("receipt-r2.md" in out))

    arm = Arm("N11 negative: the same receipt-r2.md with no EXPECTED-RED control is refused",
              "rc=1, CONTROL-MISSING")
    arms.append(arm)
    with tempfile.TemporaryDirectory() as td:
        tmp = Path(td)
        _fixture(tmp, VALID_RECEIPT.replace(
            "drop the gate file -> EXPECTED-RED GATE-NOT-EXECUTABLE",
            "drop the gate file -> the row fails"), name="receipt-r2.md")
        rc, out = _run(GATE, ["--repo", str(tmp)])
        _expect(arm, rc, out, 1, "CONTROL-MISSING")

    # ------------------- a receipt SHAPE the path glob cannot see is still a receipt
    # Measured gap 2026-10-26 (SELF-AUDIT item 6 of TC-20261025-task-record-gate): the
    # corpus was path-only, so a lane that invented a different directory or file name
    # (`state/<other>/...`, `receipt` under another name) was neither opened nor failed -
    # a silent miss that reads exactly like a clean corpus. The shape arm makes the marker
    # authoritative; P4/N14/M3 prove it opens, refuses, and that the branch is load-bearing.
    def _shape_fixture(root: Path, receipt: str, rel: str) -> Path:
        (root / "scripts").mkdir(parents=True, exist_ok=True)
        (root / "scripts" / "ok.py").write_text("# fixture gate file\n", encoding="utf-8")
        target = root / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(receipt, encoding="utf-8", newline="\n")
        return target

    arm = Arm("P4 positive: a receipt at state/audit/<other>/handoff.md is opened and passes",
              "rc=0, PASS, the file is named in the checked list")
    arms.append(arm)
    with tempfile.TemporaryDirectory() as td:
        tmp = Path(td)
        _shape_fixture(tmp, VALID_RECEIPT, "state/audit/lane-probe/handoff.md")
        rc, out = _run(GATE, ["--repo", str(tmp)])
        _expect(arm, rc, out, 0, "PASS")
        arm.verdict(arm.ok and "handoff.md" in out,
                    arm.observed + " | names_handoff=%s" % ("handoff.md" in out))

    arm = Arm("N14 negative: the same invented-shape receipt with no reading is refused",
              "rc=1, GATE-READING-MISSING")
    arms.append(arm)
    with tempfile.TemporaryDirectory() as td:
        tmp = Path(td)
        no_reading_shape = "\n".join(
            line for line in VALID_RECEIPT.splitlines()
            if "performance-gate:" not in line and "commit-pct" not in line
            and "available-memory-pct" not in line and "leases:" not in line
            and "  reasons:" not in line)
        _shape_fixture(tmp, no_reading_shape, "state/audit/lane-probe/handoff.md")
        rc, out = _run(GATE, ["--repo", str(tmp)])
        _expect(arm, rc, out, 1, "GATE-READING-MISSING")

    arm = Arm("M3 guard mutation: deleting the shape arm lets the invented-shape receipt through",
              "mutant rc=0 where the real gate rc=1")
    arms.append(arm)
    with tempfile.TemporaryDirectory() as td:
        tmp = Path(td)
        source = GATE.read_text(encoding="utf-8")
        needle = "paths.extend(_marker_receipts(repo, {str(p.resolve()).lower() for p in paths}))"
        if needle not in source:
            arm.verdict(False, "needle for the shape arm is gone from the gate")
        else:
            mutant = tmp / "task-resolver-gate.mutant.py"
            mutant.write_text(source.replace(needle, "pass  # mutant: shape arm removed"),
                              encoding="utf-8")
            fixture_dir = tmp / "repo"
            no_reading_shape = "\n".join(
                line for line in VALID_RECEIPT.splitlines()
                if "performance-gate:" not in line and "commit-pct" not in line
                and "available-memory-pct" not in line and "leases:" not in line
                and "  reasons:" not in line)
            # The mutant must have something to PASS on, or its rc=2 NO-RECEIPTS is a
            # NO-VERDICT rather than a false green (measured: an empty corpus answers
            # rc=2, so the arm would be judging nothing).
            _shape_fixture(fixture_dir, VALID_RECEIPT, "state/work/FIXTURE-1/lane/receipt.md")
            _shape_fixture(fixture_dir, no_reading_shape, "state/audit/lane-probe/handoff.md")
            rc_mutant, out_mutant = _run(mutant, ["--repo", str(fixture_dir)])
            rc_real, _out_real = _run(GATE, ["--repo", str(fixture_dir)])
            arm.verdict(rc_mutant == 0 and rc_real == 1,
                        "mutant rc=%d (wanted 0), real rc=%d (wanted 1)" % (rc_mutant, rc_real))

    # ------------------------- a receipt that CITES a cache hash must name the cache's source
    # Measured gap 2026-10-25: this repo's own receipt cited `CACHED GREEN` + a cache hash for a
    # round while the checker that produced it had been rebuilt underneath, with no tool identity
    # in the payload. The trigger is the hash citation (not the phrase `CACHED GREEN`, which three
    # older records use while explaining that a cached green is not evidence) and it is
    # forward-looking from the cutover.
    cache_price = (
        "\n## CACHE/PRICE\n\n"
        "- cache: hit=1 write=1 per run (universe: fixture, instrument: this selftest)\n"
        "- price: $0.00 (source: fixture, nothing billed)\n"
        "- when-failed: 2026-10-25T00:00:00-03:00 - the fixture never ran\n"
        "- where-failed: nowhere - fixture\n"
        "- source: cache hash 6a89670e bound to checker sha256 4a2d7c4b, measured in the fixture\n"
    )
    citing = VALID_RECEIPT + "\ncache identity: hash d6556142:25358 from the closure gate\n"

    arm = Arm("P3 positive: a cache-hash citation with a complete CACHE/PRICE passes", "rc=0, PASS")
    arms.append(arm)
    with tempfile.TemporaryDirectory() as td:
        tmp = Path(td)
        _fixture(tmp, citing + cache_price)
        rc, out = _run(GATE, ["--repo", str(tmp)])
        _expect(arm, rc, out, 0, "PASS")

    arm = Arm("N12 negative: a cache-hash citation with no CACHE/PRICE is refused",
              "rc=1, CACHE-SOURCE-MISSING")
    arms.append(arm)
    with tempfile.TemporaryDirectory() as td:
        tmp = Path(td)
        _fixture(tmp, citing)
        rc, out = _run(GATE, ["--repo", str(tmp)])
        _expect(arm, rc, out, 1, "CACHE-SOURCE-MISSING")

    arm = Arm("N13 negative: CACHE/PRICE with a stubbed source is refused",
              "rc=1, CACHE-SOURCE-STUB")
    arms.append(arm)
    with tempfile.TemporaryDirectory() as td:
        tmp = Path(td)
        _fixture(tmp, citing + cache_price.replace(
            "- source: cache hash 6a89670e bound to checker sha256 4a2d7c4b, measured in the fixture",
            "- source: n/a"))
        rc, out = _run(GATE, ["--repo", str(tmp)])
        _expect(arm, rc, out, 1, "CACHE-SOURCE-STUB")

    # -------------------------------------- the real gate file was not mutated
    arm = Arm("Z1 the gate under test is byte-identical to its pre-control bytes",
              "sha256 unchanged")
    arms.append(arm)
    arm.verdict(_sha(GATE) == gate_sha_before,
                "sha256=%s" % _sha(GATE)[:16])

    return arms


def main(argv: list[str] | None = None) -> int:
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass
    arms = run_all()
    failed = [a for a in arms if not a.ok]
    for arm in arms:
        print("%-4s %s\n       predicted: %s\n       observed:  %s"
              % ("OK" if arm.ok else "FAIL", arm.name, arm.predicted, arm.observed))
    print("\nTASK-RESOLVER-GATE CONTROLS %d/%d" % (len(arms) - len(failed), len(arms)))
    return 1 if failed else 0


def test_task_resolver_gate_controls() -> None:
    """pytest entry point: every arm must hold."""
    arms = run_all()
    failed = [a for a in arms if not a.ok]
    assert not failed, "; ".join("%s -> %s" % (a.name, a.observed) for a in failed)


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
