"""A rail gate that executes nothing must never print GREEN or exit 0.

MEASURED 2026-12-02 on origin/main 125c7829: `scripts/revival-gate.py --meta-only`
spent every rail as a skip (scripts/revival-gate.py:341-342) while the summary
still printed `revival-gate: GREEN` (scripts/revival-gate.py:555), and a
required `SKIPPED-OPT-IN` row exited rc 0 (scripts/revival-gate.py:305/337).
scripts/verify.ps1:250 then published `STEP 1 revival rails: PASS` for a run that
judged no rail. A zero-rail run is rc 3 `CANNOT-RUN / NO-RAILS-RAN` naming the
flag that caused it.
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
GATE = ROOT / "scripts" / "revival-gate.py"


def _fixture(tmp_path: Path) -> Path:
    """A repo whose rails are instant, deterministic PASS stubs."""
    rails = tmp_path / "harness" / "rails"
    rails.mkdir(parents=True)
    scripts = tmp_path / "scripts"
    scripts.mkdir()
    (rails / "feature_map_sync.py").write_text(
        "import json\nprint(json.dumps({'verdict': 'PASS', 'problems': []}))\n",
        encoding="utf-8",
    )
    (rails / "loop_friction_audit.py").write_text(
        "import json\nprint(json.dumps({'verdict': 'PASS', 'frictions': []}))\n",
        encoding="utf-8",
    )
    (scripts / "angles-harness.py").write_text(
        "import json\nprint(json.dumps({'rows': []}))\n",
        encoding="utf-8",
    )
    return tmp_path


def _run_gate(repo: Path, *args: str) -> subprocess.CompletedProcess[str]:
    # PATH="" kills the PATH-resolved codeintel producer; the module fallback
    # may still answer, so this fixture only controls which rails execute.
    env = dict(os.environ)
    env["PATH"] = ""
    return subprocess.run(
        [sys.executable, str(GATE), "--repo", str(repo), *args],
        cwd=str(ROOT),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=180,
        env=env,
    )


def test_meta_only_executes_zero_rails_and_never_greens(tmp_path):
    out = _run_gate(_fixture(tmp_path), "--require", "feature_map", "--meta-only")
    text = out.stdout + out.stderr
    assert out.returncode != 0, text
    assert "revival-gate: GREEN" not in text, text
    assert "NO-RAILS-RAN" in text, text
    assert "--meta-only" in text, text


def test_meta_only_zero_rails_is_typed_cannot_run_in_json(tmp_path):
    out = _run_gate(_fixture(tmp_path), "--require", "feature_map",
                    "--meta-only", "--json")
    payload = json.loads(out.stdout)
    assert payload["rc"] == 3, payload
    assert payload["verdict"] == "CANNOT-RUN", payload
    assert payload["reason"] == "NO-RAILS-RAN", payload
    assert payload["caused_by"] == "--meta-only", payload
    assert all(row["measured"] in ("SKIPPED", "SKIPPED-OPT-IN")
               for row in payload["gates"]), payload


def test_one_executed_rail_still_greens(tmp_path):
    out = _run_gate(_fixture(tmp_path), "--require", "feature_map")
    text = out.stdout + out.stderr
    assert out.returncode == 0, text
    assert "revival-gate: GREEN" in text, text


def test_required_skipped_opt_in_cannot_be_green(tmp_path):
    # The opt-in e2e row is non-failing ONLY when another rail actually ran.
    # Requested alone it executed nothing, so the run is CANNOT-RUN rc 3; the
    # fixture has no budget rail script, so the e2e row itself reads CANNOT-RUN
    # and that red required row is what closes the gate.
    out = _run_gate(_fixture(tmp_path), "--require", "budgets:e2e")
    text = out.stdout + out.stderr
    assert out.returncode != 0, text
    assert "revival-gate: GREEN" not in text, text
    assert "CANNOT-RUN     budgets:e2e          req" in text, text


def test_unrequested_e2e_row_stays_nonfailing_when_another_rail_runs(tmp_path):
    out = _run_gate(_fixture(tmp_path), "--require", "feature_map")
    text = out.stdout + out.stderr
    assert out.returncode == 0, text
    # The omission is still visible, never silently promoted to a measurement.
    assert "NOT-APPLICABLE budgets:e2e" in text, text
    assert "SKIPPED-OPT-IN" not in text, text


def test_gate_selfcheck_holds_the_zero_rail_contract():
    out = subprocess.run(
        [sys.executable, str(GATE), "--selfcheck"],
        cwd=str(ROOT), capture_output=True, text=True, timeout=60,
        encoding="utf-8", errors="replace",
    )
    assert out.returncode == 0, out.stdout + out.stderr
    assert "revival-gate selfcheck: ok" in out.stdout, out.stdout
