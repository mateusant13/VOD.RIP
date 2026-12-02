"""No false green: a revival-gate run that executed zero rails is never rc 0.

Contract (measured defect 2026-12-02): `scripts/revival-gate.py --meta-only`
used to skip every budget rail with rc-0 SKIPPED rows and could still print
`revival-gate: GREEN` / exit 0, and `scripts/verify.ps1` STEP 1 then printed
`STEP 1 revival rails: PASS` (verify.ps1:250). A gate that runs zero rails must
emit a typed CANNOT-RUN / NO-RAILS-RAN with rc 3 naming the flag; SKIPPED-OPT-IN
stays non-failing only when at least one other rail actually ran.

These tests run the REAL gate binary as a subprocess against a scratch repo
whose vendored rail scripts all print passing JSON, so `--meta-only` is the only
thing standing between the run and a false GREEN. No rail logic is mocked.
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
GATE = REPO_ROOT / "scripts" / "revival-gate.py"

_PASSING_RAIL = (
    'print("{\\"results\\": [{\\"id\\": \\"x\\"}], \\"failures\\": [], '
    '\\"problems\\": [], \\"frictions\\": [], \\"verdict\\": \\"PASS\\"}")\n'
)
_ANGLES_RAIL = 'print("{\\"rows\\": []}")\n'


def _no_window_kwargs() -> dict:
    """Console-hidden child: a console-less parent spawning a console program
    paints a window on the owner's desktop (same flags as the gate itself)."""
    if os.name != "nt":
        return {}
    info = subprocess.STARTUPINFO()
    info.dwFlags |= subprocess.STARTF_USESHOWWINDOW
    info.wShowWindow = subprocess.SW_HIDE
    return {"creationflags": getattr(subprocess, "CREATE_NO_WINDOW", 0), "startupinfo": info}


def _fake_repo(tmp_path: Path) -> Path:
    """A repo root whose vendored rails all pass, so only --meta-only can skip."""
    root = tmp_path / "repo"
    rails = root / "harness" / "rails"
    rails.mkdir(parents=True)
    (root / "scripts").mkdir(parents=True)
    for name in ("benchmark_history", "feature_map_sync", "loop_friction_audit"):
        (rails / f"{name}.py").write_text(_PASSING_RAIL, encoding="utf-8")
    (root / "scripts" / "angles-harness.py").write_text(_ANGLES_RAIL, encoding="utf-8")
    return root


def _run_gate(root: Path, *args: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        [sys.executable, str(GATE), "--repo", str(root), *args],
        capture_output=True, text=True, timeout=120, **_no_window_kwargs(),
    )


def test_meta_only_runs_zero_rails_and_is_never_green(tmp_path):
    """RED-turned-GREEN: --meta-only executes no rail, so rc must be 3 and the
    summary must say NO-RAILS-RAN naming the flag, never GREEN."""
    root = _fake_repo(tmp_path)
    proc = _run_gate(root, "--meta-only")
    out = proc.stdout + proc.stderr
    assert proc.returncode == 3, out
    assert "revival-gate: GREEN" not in out, out
    assert "NO-RAILS-RAN" in out, out
    assert "--meta-only" in out, out
    assert "CANNOT-RUN" in out, out


def test_meta_only_json_carries_typed_no_rails_ran(tmp_path):
    root = _fake_repo(tmp_path)
    proc = _run_gate(root, "--meta-only", "--json")
    assert proc.returncode == 3, proc.stdout + proc.stderr
    payload = json.loads(proc.stdout)
    assert payload["rc"] == 3
    assert payload.get("error") == "NO-RAILS-RAN"
    assert payload.get("flag") == "--meta-only"
    # Every rail row is a named omission, none executed.
    assert payload["gates"], payload
    assert all(g["measured"] in ("SKIPPED", "SKIPPED-OPT-IN") for g in payload["gates"])


def test_real_run_with_executed_rails_can_still_be_green(tmp_path):
    """Control: once at least one rail actually runs, the verdict vocabulary is
    unchanged and a green gate is still GREEN / rc 0."""
    root = _fake_repo(tmp_path)
    proc = _run_gate(root, "--require", "feature_map,angles")
    out = proc.stdout + proc.stderr
    assert proc.returncode == 0, out
    assert "revival-gate: GREEN" in out, out
    assert "NO-RAILS-RAN" not in out, out
    # SKIPPED-OPT-IN stays non-failing only because other rails did run.
    assert "budgets:e2e" in out and "opt-in rail" in out, out


def test_selfcheck_pins_the_zero_rail_rule():
    proc = subprocess.run(
        [sys.executable, str(GATE), "--selfcheck"],
        capture_output=True, text=True, timeout=60, **_no_window_kwargs(),
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "selfcheck: ok" in proc.stdout
