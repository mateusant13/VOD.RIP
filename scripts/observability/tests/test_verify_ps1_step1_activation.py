"""Level-3/4 activation proof for STEP 1 of scripts/verify.ps1.

The law pin in ``test_laws.py`` only READS the wrapper's text: a string can sit
in a comment forever. This file cuts the REAL STEP 1 bytes out of verify.ps1 at
test time and runs them through ``pwsh`` with only the external-process leaf
(``Invoke-HiddenNative``) replaced by a recording fake. The exit code the fake
reports is driven per case, so a wrapper that stops dispatching the gate, or
stops folding its rc, turns these tests red without mocking the code under
test. No heavy rail is launched and the real repo is never written to.
"""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
from datetime import date, datetime
from pathlib import Path

import pytest


def _no_window_kwargs() -> dict:
    """pwsh is a console program; keep it off the owner's desktop.

    Same two flags as scripts/lib/HiddenProcess.ps1, and the same helper shape
    test_laws.py already uses for its descendant checker.
    """
    if os.name != "nt":
        return {}
    info = subprocess.STARTUPINFO()
    info.dwFlags |= subprocess.STARTF_USESHOWWINDOW
    info.wShowWindow = subprocess.SW_HIDE
    return {"creationflags": 0x08000000, "startupinfo": info}

HERE = Path(__file__).resolve().parent
GATE_DIR = HERE.parent
REPO_ROOT = GATE_DIR.parents[1]
VERIFY_PS1 = REPO_ROOT / "scripts" / "verify.ps1"

FAKE_OUT = "FAKE_REVIVAL_GATE_STDOUT"


def _ps(s: str) -> str:
    """A PowerShell single-quoted literal (single quotes doubled)."""
    return "'" + s.replace("'", "''") + "'"


def _real_bytes() -> tuple[str, str]:
    """Return (STEP 1 block, Strict-fold tail) copied verbatim from verify.ps1."""
    text = VERIFY_PS1.read_text(encoding="utf-8")
    lines = text.splitlines()
    start = next(
        i for i, line in enumerate(lines)
        if line.strip() == "$revivalNotMeasured = $false"
    )
    end = next(
        i for i, line in enumerate(lines)
        if i > start and "RUN the gate. Output to a file" in line
    )
    fold = next(
        i for i, line in enumerate(lines)
        if line.startswith("if ($Strict -and")
    )
    step1 = "\n".join(lines[start:end])
    tail = "\n".join(lines[fold:])
    # Guard the seam itself: if markers drift, fail loudly instead of running
    # an empty harness that would pass for the wrong reason.
    assert "revival-gate.py" in step1, "STEP 1 extraction found no gate dispatch"
    assert "Invoke-HiddenNative" in step1, "STEP 1 extraction found no launcher"
    assert "$revivalExit" in step1, "STEP 1 extraction found no rc folding"
    assert "exit 3" in tail and "exit $gateExit" in tail, "tail extraction incomplete"
    return step1, tail


def _harness(tmp_path: Path, rc: int, *, skip: bool, strict: bool,
             e2e: bool = False) -> tuple[Path, Path]:
    step1, tail = _real_bytes()
    calls = tmp_path / "calls.jsonl"
    verdict = tmp_path / "verdict.json"
    script = tmp_path / "step1-harness.ps1"
    python = sys.executable
    # Everything outside the two extracted slices is a controlled preamble:
    # the fake leaf records its argv to disk immediately (so it survives an
    # ``exit`` inside STEP 1) and returns the rc this case asked for.
    script.write_text(
        f"""$ErrorActionPreference = 'Stop'
function Invoke-HiddenNative {{
  param(
    [Parameter(Mandatory=$true)][string]$FilePath,
    [string[]]$Arguments = @(),
    [string]$WorkingDirectory,
    [int]$TimeoutMs = 0,
    [switch]$InheritIO
  )
  $rec = @{{ FilePath = $FilePath; Arguments = @($Arguments) }}
  $rec | ConvertTo-Json -Compress -Depth 5 | Add-Content -LiteralPath {_ps(str(calls))} -Encoding UTF8
  return [pscustomobject]@{{ Exit = {rc}; Out = '{FAKE_OUT}'; Err = ''; TimedOut = $false; Error = $false }}
}}
$here = {_ps(str(VERIFY_PS1.parent))}
$python = {_ps(python)}
$repoRoot = {_ps(str(tmp_path / "repo"))}
$verdictFile = {_ps(str(verdict))}
$SkipRevival = ${'true' if skip else 'false'}
$E2e = ${'true' if e2e else 'false'}
$Strict = ${'true' if strict else 'false'}
$recordsNotMeasured = $false
$gateExit = 0

# ---- BEGIN verbatim STEP 1 bytes from scripts/verify.ps1 ----
{step1}
# ---- END verbatim STEP 1 bytes ----

# ---- BEGIN verbatim Strict-fold tail from scripts/verify.ps1 ----
{tail}
# ---- END verbatim Strict-fold tail ----
""",
        encoding="utf-8",
    )
    return script, calls


def _run(tmp_path: Path, rc: int, *, skip: bool = False,
         strict: bool = False, e2e: bool = False) -> tuple[subprocess.CompletedProcess, list[dict]]:
    pwsh = shutil.which("pwsh")
    if not pwsh:
        # The quality auditor reads the expiry tag from the SKIP STATEMENT, not
        # from the line above it: the tag must sit inside the open call.
        pytest.skip(
            # skip-until: 2027-06-30 needs pwsh on PATH; install PowerShell 7 to restore the STEP 1 activation proof
            "CANNOT-MEASURE: pwsh is not on PATH; STEP 1 activation proof DID NOT RUN"
        )
    script, calls = _harness(tmp_path, rc, skip=skip, strict=strict, e2e=e2e)
    proc = subprocess.run(
        [pwsh, "-NoProfile", "-File", str(script)],
        cwd=str(tmp_path), capture_output=True, text=True, timeout=60,
        **_no_window_kwargs(),
    )
    invocations = []
    if calls.exists():
        invocations = [
            json.loads(line) for line in
            calls.read_text(encoding="utf-8-sig").splitlines() if line.strip()
        ]
    return proc, invocations


def _assert_dispatch(tmp_path: Path, invocations: list[dict], *, e2e: bool = False) -> None:
    assert len(invocations) == 1, invocations
    inv = invocations[0]
    expected = [
        str(VERIFY_PS1.parent / "revival-gate.py"),
        "--repo",
        str(tmp_path / "repo"),
        "--require",
        "budgets:basic,feature_map,angles",
    ]
    if e2e:
        expected += ["--add", "budgets:e2e"]
    assert os.path.normcase(inv["FilePath"]) == os.path.normcase(sys.executable)
    got = inv["Arguments"]
    assert os.path.normcase(got[0]) == os.path.normcase(expected[0]), got
    # The whole argv is the contract: a dropped --require or an extra rail is
    # a wrapper drift, even if the gate script and repo path still match.
    assert got[1:] == expected[1:], got


class TestStep1ActivationThroughRealCaller:
    def test_rc0_prints_pass_and_does_not_exit_2(self, tmp_path):
        proc, inv = _run(tmp_path, rc=0)
        out = proc.stdout + proc.stderr
        assert proc.returncode == 0, out
        assert "STEP 1 revival rails: PASS" in proc.stdout, out
        assert "STEP 1 revival rails: RED" not in proc.stdout, out
        assert "STEP 1 revival rails: NOT_MEASURED" not in proc.stdout, out
        assert FAKE_OUT in proc.stdout, out  # the fake's log was read back
        _assert_dispatch(tmp_path, inv)

        # -Strict must not turn a FULLY MEASURED step into exit 3: the real
        # fold requires a not-measured conjunct, not just $gateExit -eq 0.
        strict_dir = tmp_path / "strict"
        strict_dir.mkdir()
        strict, strict_inv = _run(strict_dir, rc=0, strict=True)
        strict_out = strict.stdout + strict.stderr
        assert strict.returncode == 0, strict_out
        assert "STEP 1 revival rails: PASS" in strict.stdout, strict_out
        assert "a step did not judge its surface" not in strict.stdout, strict_out
        _assert_dispatch(strict_dir, strict_inv)

    def test_rc2_prints_red_and_exits_2(self, tmp_path):
        proc, inv = _run(tmp_path, rc=2)
        out = proc.stdout + proc.stderr
        assert proc.returncode == 2, out
        assert "STEP 1 revival rails: RED" in proc.stdout, out
        assert "STEP 1 revival rails: PASS" not in proc.stdout, out
        assert FAKE_OUT in proc.stdout, out
        _assert_dispatch(tmp_path, inv)

    def test_rc3_prints_not_measured_and_strict_exits_3(self, tmp_path):
        plain, plain_inv = _run(tmp_path, rc=3)
        plain_out = plain.stdout + plain.stderr
        assert plain.returncode == 0, plain_out  # not_measured alone is not red
        assert "STEP 1 revival rails: NOT_MEASURED" in plain.stdout, plain_out
        assert "a step did not judge its surface" not in plain.stdout, plain_out
        _assert_dispatch(tmp_path, plain_inv)

        strict_dir = tmp_path / "strict"
        strict_dir.mkdir()
        strict, strict_inv = _run(strict_dir, rc=3, strict=True)
        strict_out = strict.stdout + strict.stderr
        assert strict.returncode == 3, strict_out
        assert "STEP 1 revival rails: NOT_MEASURED" in strict.stdout, strict_out
        assert "NOT_MEASURED - a step did not judge its surface" in strict.stdout, strict_out
        _assert_dispatch(strict_dir, strict_inv)

    def test_skip_revival_prints_not_measured_and_never_invokes_gate(self, tmp_path):
        proc, inv = _run(tmp_path, rc=0, skip=True)
        out = proc.stdout + proc.stderr
        assert proc.returncode == 0, out
        assert "STEP 1 revival rails: NOT_MEASURED (-SkipRevival)" in proc.stdout, out
        assert inv == [], inv  # the leaf was never handed revival-gate.py

        strict_dir = tmp_path / "strict-skip"
        strict_dir.mkdir()
        strict, strict_inv = _run(strict_dir, rc=0, skip=True, strict=True)
        strict_out = strict.stdout + strict.stderr
        assert strict.returncode == 3, strict_out  # skipped is never a pass
        assert "STEP 1 revival rails: NOT_MEASURED (-SkipRevival)" in strict.stdout, strict_out
        assert strict_inv == [], strict_inv

    def test_e2e_flag_adds_the_registered_journeys_rail(self, tmp_path):
        proc, inv = _run(tmp_path, rc=0, e2e=True)
        out = proc.stdout + proc.stderr
        assert proc.returncode == 0, out
        assert "STEP 1 revival rails: PASS" in proc.stdout, out
        _assert_dispatch(tmp_path, inv, e2e=True)
        assert "budgets:e2e" in inv[0]["Arguments"], inv


class TestMissingPwshIsDeclaredCannotMeasure:
    def test_the_host_tool_gap_is_bounded_and_not_a_silent_pass(self):
        lines = Path(__file__).read_text(encoding="utf-8").splitlines()
        call = next(i for i, line in enumerate(lines)
                    if "CANNOT-MEASURE: pwsh is not on PATH" in line)
        # Spelled through concatenation so this guard itself is not a skip site.
        opener = next(i for i in range(call - 1, call - 4, -1)
                      if lines[i].lstrip().startswith("pytest" + "." + "skip("))
        match = re.search(r"skip-until:\s*(\d{4}-\d{2}-\d{2})",
                          "\n".join(lines[opener:call + 1]))
        assert match, lines[opener:call + 1]
        assert datetime.strptime(match.group(1), "%Y-%m-%d").date() > date.today()
        assert "DID NOT RUN" in lines[call], lines[call]
