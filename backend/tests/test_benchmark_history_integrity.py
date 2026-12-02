"""The budget rail must not green a run it never compared.

MEASURED in the 2026-11-26/27 ledger:

* ``benchmarks/history.jsonl:1`` carried deltas of +17.32 / +39.39 / +89.31 %
  against a 15 % tolerance and still said ``PASS``.
* ``:4`` was ``passed: true`` with ``regression_check: "NOT-RUN-NO-BASELINE"``
  and ``metrics_compared: 0`` — a gate that compared nothing.
* ``:3`` reported ``ledger_heartbeat_age_s = 1.1`` from
  ``samples: [55.4, 57.0, 1.1]`` — the minimum, not the population.
* the stale-rung ceiling read 12 000 ms in ``:2``, 8 000 ms in ``:3`` and
  ``budgets.json:107`` while the code's own cap is 12 s; 12 000 equals the cap,
  so no sample could ever exceed it.
* the basic-only first baseline row meant subsystem/e2e rows were never
  compared against their own tier.

The rail is a pure function over files, so every arm below runs it against a
scratch repo and reads the JSON it prints. No product code is mocked.
"""
from __future__ import annotations

import contextlib
import importlib.util
import io
import json
import sys
from pathlib import Path

RAIL = Path(__file__).resolve().parents[2] / "harness" / "rails" / "benchmark_history.py"


def _rail():
    """Load `harness/rails/benchmark_history.py` by path: `harness/` is not a package."""
    spec = importlib.util.spec_from_file_location("benchmark_history_under_test", RAIL)
    assert spec and spec.loader, RAIL
    module = importlib.util.module_from_spec(spec)
    sys.modules["benchmark_history_under_test"] = module
    spec.loader.exec_module(module)
    return module


rail = _rail()


def _write_budgets(repo: Path, metrics: list[dict], tol: float = 15.0) -> None:
    (repo / "benchmarks").mkdir(parents=True, exist_ok=True)
    (repo / "benchmarks" / "budgets.json").write_text(
        json.dumps({"schema": "revival.budgets/v1",
                    "regression_tolerance_pct": tol,
                    "metrics": metrics}, indent=2),
        encoding="utf-8", newline="\n")


def _write_history(repo: Path, rows: list[dict]) -> None:
    (repo / "benchmarks").mkdir(parents=True, exist_ok=True)
    (repo / "benchmarks" / "history.jsonl").write_text(
        "".join(json.dumps(row) + "\n" for row in rows),
        encoding="utf-8", newline="\n")


def _json_probe(repo: Path, name: str, payload: dict) -> str:
    script = repo / f"{name}.py"
    script.write_text(
        "import json\n"
        f"print(json.dumps({payload!r}))\n",
        encoding="utf-8", newline="\n")
    # ABSOLUTE: the rail runs the command with `cwd=repo`, so a relative script
    # path resolves against the parent of repo and the probe never runs.
    return f'"{sys.executable}" "{script.resolve()}"'


def _counter_probe(repo: Path, name: str, values: list[float]) -> str:
    script = repo / f"{name}.py"
    script.write_text(
        "import json\n"
        "from pathlib import Path\n"
        f"values = {values!r}\n"
        "p = Path(__file__).with_suffix('.count')\n"
        "n = int(p.read_text()) if p.is_file() else 0\n"
        "p.write_text(str(n + 1))\n"
        "print(json.dumps({'ms': values[n % len(values)]}))\n",
        encoding="utf-8", newline="\n")
    # ABSOLUTE, and the counter state lives beside the script, so `--samples 3`
    # really repeats the SAME probe and the median is over three real reads.
    return f'"{sys.executable}" "{script.resolve()}"'


def _invoke(argv: list[str]) -> tuple[int, dict]:
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        rc = rail.main(argv)
    text = buf.getvalue()
    return rc, json.loads(text) if text.strip() else {}


def _metric(mid: str, tier: str, command: str, key: str, **extra) -> dict:
    metric = {"id": mid, "tier": tier, "direction": "lower_is_better",
              "ceiling": 1000.0, "command": command,
              "parse_mode": "json_key", "parse_pattern": key}
    metric.update(extra)
    return metric


def _row(mid: str, tier: str, value: float, **extra) -> dict:
    result = {"id": mid, "tier": tier, "direction": "lower_is_better",
              "value": value, "verdict": "PASS"}
    result.update(extra)
    return result


def _baseline(label_row: str, tier: str, results: list[dict]) -> dict:
    return {"ts": f"2026-11-26T00:00:{label_row}Z", "label": "baseline",
            "tier_filter": tier, "passed": True, "results": results}


def test_baseline_is_selected_per_tier_not_first_row(tmp_path):
    """A subsystem metric must compare against the subsystem baseline, not row 1."""
    basic_cmd = _json_probe(tmp_path, "basic_probe", {"ms": 50.0})
    sub_cmd = _json_probe(tmp_path, "sub_probe", {"v": 100.0})
    _write_budgets(tmp_path, [
        _metric("basic.metric", "basic", basic_cmd, "ms"),
        _metric("subsystem.metric", "subsystem", sub_cmd, "v", ceiling=500.0),
    ])
    # The real ledger order: a basic-only baseline first, subsystem second.
    _write_history(tmp_path, [
        _baseline("42", "basic", [_row("basic.metric", "basic", 50.0)]),
        _baseline("46", "subsystem", [_row("subsystem.metric", "subsystem", 100.0)]),
    ])

    rc, snap = _invoke(["run", "--repo", str(tmp_path), "--tier", "all", "--no-record"])

    assert rc == 0, snap
    assert snap["regression_check"] == "RUN"
    assert snap["metrics_compared"] == 2
    by_id = {r["id"]: r for r in snap["results"]}
    assert by_id["basic.metric"]["baseline"] == 50.0
    assert by_id["basic.metric"]["baseline_source"]["tier"] == "basic"
    # The old code took the first baseline row, so this value was None.
    assert by_id["subsystem.metric"]["baseline"] == 100.0
    assert by_id["subsystem.metric"]["baseline_source"]["tier"] == "subsystem"
    assert [b["tier"] for b in snap["baseline_set"]] == ["basic", "subsystem"]


def test_no_comparison_is_never_green(tmp_path):
    """metrics_compared=0 must refuse (rc 3), never pass=true."""
    basic_cmd = _json_probe(tmp_path, "basic_probe", {"ms": 50.0})
    e2e_cmd = _json_probe(tmp_path, "e2e_probe", {"x": 95.0})
    _write_budgets(tmp_path, [
        _metric("basic.metric", "basic", basic_cmd, "ms"),
        _metric("e2e.metric", "e2e", e2e_cmd, "x", direction="higher_is_better", ceiling=90.0),
    ])
    _write_history(tmp_path, [])

    rc, snap = _invoke(["run", "--repo", str(tmp_path), "--label", "gate",
                        "--gate", "--no-record"])

    assert rc == 3, snap
    assert snap["passed"] is False
    assert snap["regression_check"] == "NOT-RUN-NO-BASELINE"
    assert snap["metrics_compared"] == 0
    assert any("NOT-RUN-NO-BASELINE" in failure for failure in snap["failures"])
    assert all(isinstance(r.get("denominator"), int) for r in snap["results"])


def test_tolerance_is_enforced_without_gate(tmp_path):
    """+60 % against a 15 % tolerance is REGRESSED on a plain run, not PASS."""
    cmd = _json_probe(tmp_path, "slow_probe", {"ms": 80.0})
    _write_budgets(tmp_path, [_metric("basic.metric", "basic", cmd, "ms")], tol=15.0)
    _write_history(tmp_path, [
        _baseline("42", "basic", [_row("basic.metric", "basic", 50.0)]),
    ])

    rc, snap = _invoke(["run", "--repo", str(tmp_path), "--label", "wave", "--no-record"])

    assert rc == 1, snap
    result = snap["results"][0]
    assert result["delta_vs_baseline_pct"] == 60.0
    assert result["verdict"] == "REGRESSED"
    assert snap["passed"] is False


def test_selection_rule_is_p50_not_min(tmp_path):
    """[55.4, 57.0, 1.1] must select 55.4; the 1.1 minimum is a cherry-pick."""
    cmd = _counter_probe(tmp_path, "counter_probe", [55.4, 57.0, 1.1])
    _write_budgets(tmp_path, [_metric("basic.metric", "basic", cmd, "ms")], tol=15.0)
    _write_history(tmp_path, [
        _baseline("42", "basic", [_row("basic.metric", "basic", 55.4)]),
    ])

    rc, snap = _invoke(["run", "--repo", str(tmp_path), "--label", "samples",
                        "--samples", "3", "--no-record"])

    assert rc == 0, snap
    result = snap["results"][0]
    assert result["samples"] == [55.4, 57.0, 1.1]
    assert result["value"] == 55.4
    assert result["value"] != min(result["samples"])
    assert result["selection_rule"] == "p50"
    assert result["denominator"] == 3
    assert snap["selection_rule"] == "p50"


def test_verify_history_flags_the_five_defects(tmp_path):
    """The exact ledger shapes must be refused with typed kinds."""
    _write_budgets(tmp_path, [{
        "id": "subsystem.stale_rung_age_p95_ms", "tier": "subsystem",
        "direction": "lower_is_better", "ceiling": 8000.0,
        "contract_cap": 12000.0, "parse_mode": "json_key", "parse_pattern": "v",
    }], tol=15.0)
    _write_history(tmp_path, [
        _baseline("42", "basic", [
            _row("basic.health_localhost_ms", "basic", 14.9, ceiling=250.0,
                 baseline=12.7, delta_vs_baseline_pct=17.32)]),
        _baseline("46", "subsystem", [
            _row("subsystem.stale_rung_age_p95_ms", "subsystem", 8839.0,
                 ceiling=12000.0, denominator=100)]),
        {"ts": "2026-11-26T23:01:01Z", "label": "after", "tier_filter": "all",
         "passed": False, "results": [
             _row("subsystem.stale_rung_age_p95_ms", "subsystem", 7334.0,
                  ceiling=8000.0, denominator=100),
             _row("subsystem.ledger_heartbeat_age_s", "subsystem", 1.1,
                  samples=[55.4, 57.0, 1.1], ceiling=180.0, denominator=3)]},
        {"ts": "2026-11-27T08:59:23Z", "label": "gate", "tier_filter": "basic",
         "regression_check": "NOT-RUN-NO-BASELINE", "metrics_compared": 0,
         "passed": True, "results": [
             {"id": "basic.api_reachable", "tier": "basic", "verdict": "CANNOT-MEASURE",
              "value": None, "ceiling": 1.0}]},
    ])

    rc, audit = _invoke(["verify-history", "--repo", str(tmp_path)])

    assert rc == 3, audit
    kinds = set(audit["violation_kinds"])
    assert {"TOLERANCE-VIOLATION", "SELECTION-VIOLATION", "NO-BASELINE-GREEN",
            "CEILING-DRIFT", "CEILING-UNFAILABLE", "MISSING-DENOMINATOR"} <= kinds
    # The selection refusal must name the p50, not the minimum.
    selection = next(v for v in audit["violations"] if v["kind"] == "SELECTION-VIOLATION")
    assert "55.4" in selection["detail"] and "1.1" in selection["detail"]
    drift = next(v for v in audit["violations"] if v["kind"] == "CEILING-DRIFT")
    assert "12000.0" in drift["detail"] and "8000.0" in drift["detail"]


def test_every_row_carries_a_denominator(tmp_path):
    """Population rows use their own numerator count; single reads use 1."""
    stale_cmd = _json_probe(tmp_path, "stale_probe",
                            {"stale_age_p95_ms": 5000.0, "stale_rows": 42})
    beat_cmd = _json_probe(tmp_path, "beat_probe", {"ledger_heartbeat_age_s": 1.1})
    _write_budgets(tmp_path, [
        _metric("subsystem.stale_rung_age_p95_ms", "subsystem", stale_cmd,
                "stale_age_p95_ms", ceiling=8000.0),
        _metric("subsystem.ledger_heartbeat_age_s", "subsystem", beat_cmd,
                "ledger_heartbeat_age_s", ceiling=180.0),
    ])

    rc, snap = _invoke(["run", "--repo", str(tmp_path), "--label", "baseline",
                        "--no-record"])

    assert rc == 0, snap
    by_id = {r["id"]: r for r in snap["results"]}
    assert by_id["subsystem.stale_rung_age_p95_ms"]["denominator"] == 42
    assert by_id["subsystem.ledger_heartbeat_age_s"]["denominator"] == 1


def test_ceiling_at_contract_cap_is_unfailable_refusal(tmp_path):
    """A ceiling equal to the contract cap can never fail a sample."""
    cmd = _json_probe(tmp_path, "stale_probe", {"v": 100.0})
    _write_budgets(tmp_path, [_metric(
        "subsystem.stale_rung_age_p95_ms", "subsystem", cmd, "v",
        ceiling=12000.0, contract_cap=12000.0)])

    rc, snap = _invoke(["run", "--repo", str(tmp_path), "--label", "baseline",
                        "--no-record"])

    assert rc == 3, snap
    assert snap["results"][0]["verdict"] == "CEILING-UNFAILABLE"
    assert snap["passed"] is False


def test_verify_history_passes_a_fixed_ledger(tmp_path):
    """GREEN after RED: a rail-written ledger with baselines/denominators audits clean."""
    basic_cmd = _json_probe(tmp_path, "basic_probe", {"ms": 50.0})
    e2e_cmd = _json_probe(tmp_path, "e2e_probe", {"x": 95.0})
    _write_budgets(tmp_path, [
        _metric("basic.metric", "basic", basic_cmd, "ms", ceiling=100.0),
        _metric("e2e.metric", "e2e", e2e_cmd, "x",
                direction="higher_is_better", ceiling=90.0),
    ])
    _write_history(tmp_path, [])

    rc_base, _ = _invoke(["run", "--repo", str(tmp_path), "--label", "baseline", "--gate"])
    rc_after, snap = _invoke(["run", "--repo", str(tmp_path), "--label", "after", "--gate"])
    assert rc_base == 0 and rc_after == 0, snap
    assert snap["regression_check"] == "RUN"

    rc_audit, audit = _invoke(["verify-history", "--repo", str(tmp_path)])

    assert rc_audit == 0, audit
    assert audit["ok"] is True and audit["violations"] == []
