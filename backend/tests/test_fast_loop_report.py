"""Focused RED->GREEN tests for fast-loop.py evidence flags.

The flags exist so a measured run can be paired with the previous run instead of
trusting a stdout line: `--report` writes the machine-readable evidence outside
the git tree, `--compare` pairs two same-workload reports, and `--show-misses`
prints the exact failing IDs inline.
"""
from __future__ import annotations

import importlib.util
import json
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "scripts" / "fast-loop.py"


def _mod():
    spec = importlib.util.spec_from_file_location("fast_loop_under_test", SCRIPT)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


JUNIT = """<?xml version="1.0" encoding="utf-8"?>
<testsuite name="pytest" tests="2">
  <testcase file="backend/tests/test_a.py" classname="test_a" name="test_ok" time="0.010"/>
  <testcase file="backend/tests/test_a.py" classname="test_a" name="test_bad" time="0.020">
    <failure message="boom">assert 1 == 2</failure>
  </testcase>
</testsuite>
"""


def _patch_run(monkeypatch, mod, rc=1):
    def fake_run(files, timeout_s, junit=None):
        assert junit is not None
        Path(junit).write_text(JUNIT, encoding="utf-8")
        return rc

    monkeypatch.setattr(mod, "select", lambda changed, *, include_all: (
        ["test_a.py"], [("test_a.py", ["backend/a.py"])],
        {"py_files": 1, "parsed": 0, "cached": 1}))
    monkeypatch.setattr(mod, "_run_pytest", fake_run)


def test_report_refuses_git_tree(capsys):
    mod = _mod()
    rc = mod.main(["--report", "scripts/inside.json", "--dry-run", "--changed", "backend/a.py"])
    captured = capsys.readouterr()
    assert rc == 2
    assert "inside the git tree" in captured.out


def test_report_compare_and_show_misses(monkeypatch, tmp_path, capsys):
    mod = _mod()
    _patch_run(monkeypatch, mod)
    workload = mod._workload(["test_a.py"], False)
    prev = tmp_path / "prev.json"
    prev.write_text(json.dumps({
        "schema": mod.REPORT_SCHEMA,
        "workload": workload,
        "per_test_ms": {
            "backend/tests/test_a.py::test_a::test_ok": 30.0,
            "backend/tests/test_a.py::test_a::test_bad": 20.0,
            "backend/tests/test_a.py::test_a::test_gone": 5.0,
        },
    }), encoding="utf-8")
    out = tmp_path / "run.json"
    rc = mod.main(["--changed", "backend/a.py", "--report", str(out),
                   "--compare", str(prev), "--show-misses", "5"])
    captured = capsys.readouterr()
    assert rc == 1
    data = json.loads(out.read_text(encoding="utf-8"))
    assert data["workload"]["key"] == workload["key"]
    assert data["p50_ms"] == 20.0
    assert data["p95_ms"] == 20.0
    assert isinstance(data["total_wall_s"], float)
    assert data["quality"]["failed"] == 1
    assert [m["id"] for m in data["misses"]] == ["backend/tests/test_a.py::test_a::test_bad"]
    assert "+1 improved / -0 regressed" in captured.out
    assert "backend/tests/test_a.py::test_a::test_ok" in captured.out
    assert "id | latency | expected | actual | reason" in captured.out
    assert ("backend/tests/test_a.py::test_a::test_bad | 20.0 ms | pass | failed | boom"
            in captured.out)


def test_compare_refuses_foreign_workload(monkeypatch, tmp_path, capsys):
    mod = _mod()
    _patch_run(monkeypatch, mod)
    prev = tmp_path / "prev.json"
    prev.write_text(json.dumps({"workload": {"key": "sha256:other"}, "per_test_ms": {}}),
                    encoding="utf-8")
    rc = mod.main(["--changed", "backend/a.py", "--compare", str(prev)])
    captured = capsys.readouterr()
    assert rc == 2
    assert "workload key mismatch" in captured.out


def test_compare_refuses_report_without_workload_key(monkeypatch, tmp_path, capsys):
    mod = _mod()
    _patch_run(monkeypatch, mod)
    prev = tmp_path / "prev.json"
    prev.write_text(json.dumps({"per_test_ms": {}}), encoding="utf-8")
    rc = mod.main(["--changed", "backend/a.py", "--compare", str(prev)])
    captured = capsys.readouterr()
    assert rc == 2
    assert "no workload.key" in captured.out


def test_report_refuses_dry_run(tmp_path, capsys):
    mod = _mod()
    out = tmp_path / "run.json"
    rc = mod.main(["--report", str(out), "--dry-run", "--changed", "backend/a.py"])
    captured = capsys.readouterr()
    assert rc == 2
    assert "need a real run" in captured.out
    assert not out.exists()


@pytest.mark.parametrize("flag,attr,value", [
    (["--report", "x.json"], "report", "x.json"),
    (["--compare", "x.json"], "compare", "x.json"),
    (["--show-misses", "1"], "show_misses", 1),
])
def test_new_flags_parse(flag, attr, value):
    mod = _mod()
    parser = mod.argparse.ArgumentParser()
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--changed", nargs="*", default=None)
    parser.add_argument("--report", default=None)
    parser.add_argument("--compare", default=None)
    parser.add_argument("--show-misses", type=int, default=None)
    ns = parser.parse_args([*flag, "--dry-run", "--changed", "backend/a.py"])
    assert getattr(ns, attr) == value
