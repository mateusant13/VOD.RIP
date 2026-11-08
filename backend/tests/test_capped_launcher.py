"""tools/capped.py: the ceiling for repo-local heavy work.

Owner order (watcher DM, 2026-11-08): a pytest, a build, a maintenance sweep or
a benchmark must carry a DECLARED ceiling so the owner's interactive work never
waits. These tests assert the launcher's contract — child output reaches the
caller, the child's exit code is propagated, and the child is really inside the
CPU-capped job (the mechanism, not a claim).
"""
from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]
CAPPED = REPO / "tools" / "capped.py"


def _capped(*args: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        [sys.executable, str(CAPPED), *args],
        capture_output=True, text=True, cwd=str(REPO), timeout=300,
    )


def test_child_output_reaches_the_caller():
    done = _capped("--cpu", "25", "--", sys.executable, "-c", "print('CHILD LINE')")
    assert done.returncode == 0, done.stdout + done.stderr
    assert "CHILD LINE" in done.stdout, (
        "the launcher swallowed the child's stdout — a hidden-INFO child does not "
        "inherit console handles, so the launcher must pump them"
    )
    assert "25% CPU hard cap" in done.stderr


def test_the_childs_exit_code_is_propagated():
    done = _capped("--cpu", "25", "--", sys.executable, "-c", "raise SystemExit(7)")
    assert done.returncode == 7, f"got {done.returncode}: a caller in a pipeline cannot tell success"


def test_a_missing_command_is_a_refusal_not_a_zero():
    done = _capped("--cpu", "25", "--", "definitely-not-a-real-executable-xyz")
    assert done.returncode == 125, done.stdout + done.stderr


@pytest.mark.skipif(sys.platform != "win32", reason="Job Objects are Windows-only")
def test_the_child_lands_in_the_capped_job():
    """Same mechanism as the app's own children: membership is what enforces it."""
    probe = (
        "import ctypes, os, subprocess, sys\n"
        "k32 = ctypes.WinDLL('kernel32', use_last_error=True)\n"
        "k32.OpenProcess.restype = ctypes.c_void_p\n"
        "h = k32.OpenProcess(0x1000, False, os.getpid())\n"
        "inside = ctypes.c_int(0)\n"
        # NULL job handle = "is this process in ANY job" (the launcher's)
        "k32.IsProcessInJob(ctypes.c_void_p(h), None, ctypes.byref(inside))\n"
        "print('IN_JOB', bool(inside.value))\n"
        "print('CAP', os.environ.get('VODRIP_JOB_CPU_PERCENT'))\n"
    )
    done = _capped("--cpu", "40", "--", sys.executable, "-c", probe)
    assert done.returncode == 0, done.stdout + done.stderr
    assert "IN_JOB True" in done.stdout, done.stdout
    assert "CAP 40" in done.stdout, done.stdout
