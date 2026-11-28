"""The angles gate refuses the shape it was written against.

`harness/angulos.tsv` measured 2026-11-26 held 4 032 rows, 168 route strings times 24
angles, and every one read `VERDICT: PASS` with an empty `cmd`/`expect`/`neg`; 600
of them cited `tmp/...` paths no other checkout can reproduce. A gate is only worth
having if its refusals bite, so each is proven here on a table that differs from a
clean one by exactly one defect, and the real table is asserted clean.

No product code is mocked: the gate is a pure function over files.
"""
import dataclasses
import importlib.util
import json
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]


def _load_gate():
    """Load `scripts/angles_gate.py` by path: `scripts/` is not a package."""
    path = ROOT / "scripts" / "angles_gate.py"
    spec = importlib.util.spec_from_file_location("angles_gate", path)
    assert spec and spec.loader, path
    module = importlib.util.module_from_spec(spec)
    sys.modules["angles_gate"] = module
    spec.loader.exec_module(module)
    return module


gate = _load_gate()


@dataclasses.dataclass
class Fixture:
    table: Path
    axis: Path
    validation: Path
    rows: list
    tmp: Path

    def judged(self, rows=None, fill=False):
        path = gate._write(str(self.tmp / "angulos.tsv"), rows if rows is not None else self.rows,
                           header=True)
        text = "| ID | Surface |\n|---|---|\n| VAL-01 | boots |\n"
        self.validation.write_text(text + ("| VAL-02 | # FILL |\n" if fill else ""),
                                   encoding="utf-8", newline="\n")
        return gate.check(path, str(self.axis), str(self.validation))


@pytest.fixture()
def table(tmp_path) -> Fixture:
    """A clean two-capability table: one real arm, one named hole, all 24 angles present."""
    axis = tmp_path / "features.json"
    axis.write_text(json.dumps({"capabilities": [{"id": "boot"}, {"id": "download"}]}),
                    encoding="utf-8", newline="\n")
    validation = tmp_path / "VALIDATION.md"
    validation.write_text("| ID | Surface |\n|---|---|\n| VAL-01 | boots |\n",
                          encoding="utf-8", newline="\n")
    rows = []
    for cap in ("boot", "download"):
        for code, name in gate.ANGLE_NAMES.items():
            if cap == "boot" and code == "A1":
                rows.append(["boot", "A1-happy-path", 'py -3 -c "print(1)"',
                             "rc=0;out~=1", 'py -3 -c "import sys;sys.exit(7)"',
                             "a real arm"])
            else:
                rows.append([cap, f"{code}-{name}", "", "", "", "missing: synthetic hole"])
    gate._write(str(tmp_path / "angulos.tsv"), rows, header=True)
    return Fixture(table=tmp_path / "angulos.tsv", axis=axis, validation=validation,
                   rows=rows, tmp=tmp_path)


def test_the_clean_table_is_accepted(table):
    rc, payload = table.judged()
    assert rc == 0, payload
    assert payload["verdict"] == "PASS"
    assert payload["summary"] == {"rows": 2 * len(gate.ANGLE_NAMES), "pass": 1,
                                  "hole": 2 * len(gate.ANGLE_NAMES) - 1, "malformed": 0,
                                  "capabilities": 2, "angle_classes": len(gate.ANGLE_NAMES)}


def test_a_tmp_citation_is_refused(table):
    """`tmp/wt_head/...` is another checkout: gitignored tmp/ cannot reproduce it."""
    rows = [list(r) for r in table.rows]
    rows[0][5] = "from tmp/wt_head/backend/app.py:2217"
    rc, payload = table.judged(rows)
    assert rc == 2
    assert {i["code"] for i in payload["refusals"]} == {"tmp-provenance"}


def test_a_pass_without_a_falsifier_is_refused(table):
    """The old table's exact shape: a command, a stored verdict, non-empty fields."""
    rows = [list(r) for r in table.rows]
    rows[0][2] = 'py -3 -c "print(1)"'
    rows[0][3] = rows[0][4] = ""
    rows[0][5] = "VERDICT: PASS"
    rc, payload = table.judged(rows)
    assert rc == 2
    assert "pass-without-falsifier" in {i["code"] for i in payload["refusals"]}
    assert payload["summary"]["pass"] == 0

    # And "VERDICT: PASS" is not instrument syntax on its own.
    rows[0][3] = "VERDICT: PASS"
    rows[0][4] = 'py -3 -c "import sys;sys.exit(7)"'
    rc, payload = table.judged(rows)
    assert rc == 2 and payload["summary"]["pass"] == 0, payload["summary"]


def test_an_unknown_capability_is_refused(table):
    """One id is one capability; a route string cannot describe one."""
    rows = [list(r) for r in table.rows]
    rows.append(["/api/not-a-capability", "A1-happy-path", 'py -3 -c "print(1)"',
                 "rc=0;out~=1", 'py -3 -c "import sys;sys.exit(7)"', "route-shaped id"])
    rc, payload = table.judged(rows)
    assert rc == 2
    assert "unknown-feature" in {i["code"] for i in payload["refusals"]}


def test_a_validation_placeholder_is_refused(table):
    rc, payload = table.judged(fill=True)
    assert rc == 2
    assert {i["code"] for i in payload["refusals"]} == {"validation-fill"}


def test_absent_input_is_cannot_judge_not_pass(table):
    rc, payload = gate.check(str(table.tmp / "nope.tsv"), str(table.axis), str(table.validation))
    assert rc == 3 and payload["verdict"] == "CANNOT-JUDGE", payload
    rc, payload = gate.check(str(table.table), str(table.tmp / "nope.json"), str(table.validation))
    assert rc == 3 and payload["verdict"] == "CANNOT-JUDGE", payload


def test_the_real_table_is_honest():
    """The shipped table: PASS rows derived from real arms, holes named, no tmp/ citation."""
    rc, payload = gate.check(str(ROOT / "harness" / "angulos.tsv"),
                             str(ROOT / "harness" / "features.json"),
                             str(ROOT / "revival" / "VALIDATION.md"))
    assert rc == 0, payload["refusals"][:5]
    summary = payload["summary"]
    assert summary["rows"] == summary["pass"] + summary["hole"] + summary["malformed"]
    assert summary["malformed"] == 0
    # Derived, never hardcoded: the registry is the axis `angulos.tsv` is
    # indexed by, so it grew 14 -> 24 capabilities and a literal pinned the
    # population instead of the invariant (measured 2026-11-28: `assert 24 == 14`).
    spec = json.loads((ROOT / "harness" / "features.json").read_text(encoding="utf-8"))
    assert summary["capabilities"] == len(spec["capabilities"]), (
        "every capability in harness/features.json must have an angle row"
    )
    assert summary["angle_classes"] == 24
    assert summary["pass"] > 0, "a matrix with no measured row is the old fiction"
    text = (ROOT / "harness" / "angulos.tsv").read_text(encoding="utf-8")
    assert "tmp/" not in text
    # A stored verdict is the defect this table exists to remove; a note may
    # narrate one ("never reached a VERDICT"), so key on the stored form.
    assert "VERDICT: PASS" not in text
