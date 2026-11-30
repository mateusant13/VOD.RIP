"""Focused guard tests for scripts/vodrip-research.py DB resolution.

The research CLI resolves its archive three ways: an explicit ``--db PATH``,
the ``VODRIP_ARCHIVE_DB`` env var, or the app's default data-root resolver.
That last route can silently drift onto the 283 MB C: orphan instead of the
live 20 GB H: archive.  These tests pin that every route through a small or
off-root DB emits a loud stderr warning naming the exact path and size, while
keeping the documented 0/1/2/3 exit-code contract and the import-time BLAS
pins.  Every subprocess is bounded and carries the same resource ceiling as
the CLI itself.
"""
from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
CLI = ROOT / "scripts" / "vodrip-research.py"
BACKEND = ROOT / "backend"

# The five variables the CLI pins at import (mirrors services/archive_transcribe).
THREAD_VARS = (
    "OMP_NUM_THREADS",
    "OPENBLAS_NUM_THREADS",
    "MKL_NUM_THREADS",
    "NUMEXPR_NUM_THREADS",
    "VECLIB_MAXIMUM_THREADS",
)
TIMEOUT_S = 45  # bounded: three cases stay well under the 300 s cap
WARNING_MARK = "DB GUARD WARNING"
C_ORPHAN = r"C:\VOD.RIP-data\archive.db"


def _env(**overrides: str) -> dict[str, str]:
    env = dict(os.environ)
    for var in THREAD_VARS:
        env[var] = "2"
    env["PYTHONPATH"] = str(BACKEND) + os.pathsep + env.get("PYTHONPATH", "")
    env.update(overrides)
    return env


def _run(*args: str, db_env: str | None = None) -> subprocess.CompletedProcess[str]:
    env = _env(**({"VODRIP_ARCHIVE_DB": db_env} if db_env is not None else {}))
    return subprocess.run(
        [sys.executable, str(CLI), *args],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=TIMEOUT_S,
        # impl-gate: allow-SUBPROCESS-NO-CONSOLE - pytest owns a console; each child is piped, bounded and waited on
        creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
        env=env,
        cwd=str(ROOT),
    )


def _tiny_db(tmp_path: Path) -> Path:
    db = tmp_path / "tiny_archive.db"
    db.write_bytes(b"not-a-real-archive")  # 18 bytes: far below 1 GiB
    return db


def test_help_is_clean(tmp_path: Path) -> None:
    """--help succeeds, advertises --db, and never fires the guard."""
    proc = _run("--help")
    assert proc.returncode == 0, proc.stderr
    assert "usage: vodrip-research" in proc.stdout
    assert "--db" in proc.stdout
    assert WARNING_MARK not in proc.stderr


def test_explicit_db_tiny_warns(tmp_path: Path) -> None:
    """--db PATH before the subcommand sets the resolver and warns."""
    db = _tiny_db(tmp_path)
    proc = _run("--db", str(db), "raw", "recibo")
    assert WARNING_MARK in proc.stderr, proc.stderr
    assert str(db) in proc.stderr, proc.stderr
    assert str(db.stat().st_size) in proc.stderr, proc.stderr
    assert proc.returncode in (0, 1, 2, 3), proc.returncode


def test_env_db_tiny_warns_without_flag(tmp_path: Path) -> None:
    """No --db, tiny DB via env: the guard still fires and keeps exit codes."""
    db = _tiny_db(tmp_path)
    proc = _run("raw", "recibo", db_env=str(db))
    assert WARNING_MARK in proc.stderr, proc.stderr
    assert str(db) in proc.stderr, proc.stderr
    assert str(db.stat().st_size) in proc.stderr, proc.stderr
    assert proc.returncode in (0, 1, 2, 3), proc.returncode


def test_c_orphan_path_is_refused() -> None:
    """The 283 MB C: orphan is off the H: root and must be named + refused."""
    proc = _run("raw", "recibo", db_env=C_ORPHAN)
    assert WARNING_MARK in proc.stderr, proc.stderr
    assert C_ORPHAN in proc.stderr, proc.stderr
    assert "H:" in proc.stderr, proc.stderr
    assert proc.returncode in (2, 3), proc.returncode


if __name__ == "__main__":
    raise SystemExit(pytest.main([__file__, "-q"]))
