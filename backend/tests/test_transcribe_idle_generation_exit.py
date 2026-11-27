"""An idle, spent transcribe child returns its commit by exiting.

MEASURED 2026-11-27 on a scratch worker (real parakeet + real queue):
after the idle unload logged `Unloading parakeet recognizer`, private commit
stayed at 1 643 MB with 22 MB resident — close_model() drops the recognizer
but NOT the torch/ORT/native arenas. The generation bound existed but was read
only after a completed job, so a worker that went idle never reached it.

The bound is now read on the idle path too. Only the respawned child ends:
the app-hosted loop has no respawner and must keep serving queued rows.
"""
from __future__ import annotations

import ast
import inspect
import os
import pathlib
import subprocess
import sys

import pytest

BACKEND = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(BACKEND))

from services import archive_transcribe as at  # noqa: E402


def _idle_branch() -> ast.AST:
    """The `if not pending:` branch of the real loop, from live source."""
    tree = ast.parse(inspect.getsource(at._run_worker))
    for node in ast.walk(tree):
        if not isinstance(node, ast.If):
            continue
        test = node.test
        if (
            isinstance(test, ast.UnaryOp)
            and isinstance(test.op, ast.Not)
            and isinstance(test.operand, ast.Name)
            and test.operand.id == "pending"
        ):
            return node
    raise AssertionError("the worker loop has no `if not pending:` idle branch")


def _called_names(node: ast.AST) -> set[str]:
    return {
        c.func.id
        for c in ast.walk(node)
        if isinstance(c, ast.Call) and isinstance(c.func, ast.Name)
    }


def test_the_idle_branch_reads_the_generation_bound():
    """Wiring, not a helper: pre-fix bytes check the bound only after a job."""
    names = _called_names(_idle_branch())
    assert {"_generation_action", "_generation_should_end"} & names, (
        f"the idle branch never reads the generation bound: {sorted(names)}"
    )


def test_the_idle_branch_ends_only_a_bounded_child():
    """An app-hosted worker has no respawner; only the child may exit here."""
    branch = _idle_branch()
    checks = [
        n for n in ast.walk(branch)
        if isinstance(n, ast.If)
        and any(
            isinstance(x, ast.Name) and x.id == "bounded_generation"
            for x in ast.walk(n.test)
        )
    ]
    assert checks, "the idle exit is not restricted to the respawned child"


def test_a_spent_bounded_generation_still_exits_the_clean_way():
    assert at._generation_action(True, at._GENERATION_MAX_S + 1, 0, []) == "exit"
    assert at._generation_action(True, 0.0, 1, [object()]) == "keep"
    assert at._generation_action(False, at._GENERATION_MAX_S + 1, 0, []) == "release"


def test_the_declared_private_commit_ceiling_can_end_an_idle_child(monkeypatch):
    """A ceiling that is only logged bounds nothing.

    MEASURED 2026-11-27: pid 25168 held 0.88 GB private at 9.3 min while the
    box ran at 89 % commit charge, and the 300 MB ceiling only appeared in a
    log line inside the 1800 s branch. The number must be able to refuse.
    """
    monkeypatch.setattr(at, "_process_private_commit_bytes", lambda: 900 * 1024 * 1024)
    assert at._private_commit_over_ceiling() == 900


def test_an_unmeasurable_or_small_reading_never_ends_a_healthy_worker(monkeypatch):
    """0 means 'cannot measure' as much as 'under the ceiling'."""
    monkeypatch.setattr(at, "_process_private_commit_bytes", lambda: 0)
    assert at._private_commit_over_ceiling() == 0
    monkeypatch.setattr(at, "_process_private_commit_bytes", lambda: 299 * 1024 * 1024)
    assert at._private_commit_over_ceiling() == 0


def test_the_idle_branch_consults_the_ceiling_not_only_the_clock():
    names = _called_names(_idle_branch())
    assert "_private_commit_over_ceiling" in names, (
        f"the idle branch never measures private commit: {sorted(names)}"
    )


def test_an_idle_spent_child_exits_rc0_without_a_job(tmp_path):
    """Real subprocess, real loop, scratch DB: no job, short declared bound.

    Pre-fix bytes never read the bound on the idle path, so this child stays
    alive until the test timeout. Post-fix it logs the reason and exits 0 —
    the only exit that returns native arenas to the OS.
    """
    db = tmp_path / "archive.db"
    env = dict(os.environ)
    env.update({
        "VODRIP_ARCHIVE_DB": str(db),
        "VODRIP_APP_DATA": str(tmp_path / "appdata"),
        "VODRIP_DATA_DIR": str(tmp_path / "data"),
        "VODRIP_NO_DAEMONS": "1",
        "OMP_NUM_THREADS": "2",
        "MKL_NUM_THREADS": "2",
        "OPENBLAS_NUM_THREADS": "2",
        "PYTHONDONTWRITEBYTECODE": "1",
    })
    code = (
        "import logging, sys\n"
        f"sys.path.insert(0, {str(BACKEND)!r})\n"
        "from contextlib import nullcontext\n"
        "from services import archive_transcribe as at\n"
        "# The owner's live worker holds the machine-wide mutex; this test's\n"
        "# scratch DB has its own queue, so it must not wait behind that process.\n"
        "at._transcription_worker_owner = nullcontext\n"
        "at._GENERATION_MAX_S = 0.5\n"
        "at._GENERATION_MAX_JOBS = 1\n"
        "logging.basicConfig(level=logging.INFO, format='%(message)s')\n"
        "at.run_worker(once=False, bounded_generation=True, poll_interval=0.2)\n"
    )
    proc = subprocess.run(
        [sys.executable, "-c", code], cwd=str(BACKEND), env=env,
        capture_output=True, text=True, timeout=90,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    output = proc.stdout + proc.stderr
    assert proc.returncode == 0, f"idle child did not exit cleanly: {output[-2000:]}"
    # The reason is named, so the arm checks the trigger it actually hit:
    # this child binds 1800 s by construction, so the clock cannot fire and
    # the exit must be attributed to the private-commit ceiling.
    assert "idle generation ending" in output and "idle" in output, (
        f"no idle-exit reason logged: {output[-2000:]}"
    )
    assert ("private commit over ceiling" in output
            or "generation spent" in output), (
        f"the exit did not name its trigger: {output[-2000:]}"
    )


def test_the_idle_generation_action_releases_the_host():
    # The run_worker/_run_worker signature default is owned by
    # test_transcribe_generation_bound.py::test_the_in_process_host_is_never_bounded.
    assert at._generation_action(False, at._GENERATION_MAX_S * 10, 0, []) == "release"


if __name__ == "__main__":
    raise SystemExit(pytest.main([__file__, "-q"]))
