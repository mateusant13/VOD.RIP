"""Probe: the pair-commit selftest arm is falsifiable.

Copies the shipped tool with exactly one anchor replaced (the restore call) and
runs its OWN --selftest. The arm must FAIL, which is what makes it a control.
"""
import subprocess
import sys
import tempfile
from pathlib import Path

TOOL = Path(__file__).resolve().parents[4] / "tools" / "delta_minimize.py"
ANCHOR = "        _restore_pair(targets, prior)"
MUTATION = "        pass  # MUTATION: the previous pair is not restored"

tmp = Path(tempfile.mkdtemp(dir=".", prefix="probe-pairmut-"))
src = TOOL.read_text(encoding="utf-8")
print("anchor_count", src.count(ANCHOR))
mutant = tmp / "mutant_delta_minimize.py"
mutant.write_text(src.replace(ANCHOR, MUTATION), encoding="utf-8", newline="\n")

proc = subprocess.run([sys.executable, str(mutant), "--selftest"],
                      capture_output=True, text=True, encoding="utf-8",
                      errors="replace", timeout=240)
line = [ln for ln in proc.stdout.splitlines() if "positive-pair-commit" in ln]
print("mutant_selftest_rc", proc.returncode)
print("arm_line", line)
print("PROBE-PAIRMUT", "PASS" if (proc.returncode == 1 and line and "FAIL" in line[0]) else "FAIL")
sys.exit(0)
