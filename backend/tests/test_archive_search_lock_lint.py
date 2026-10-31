"""The archive_db search-cache lock is linted, and the lint is load-bearing.

Measured 2026-10-25. `archive_db.search()` held `_search_cache_lock` (a module-level
`threading.Lock`) to compare search generations and publish atomically, then called
`_search_gen_now()`, which acquires the same lock. Same thread, non-reentrant lock: a
deterministic self-deadlock that surfaced as "pytest collection hangs", because
`_run_module_selfcheck()` calls `search()` at import time.

The tree already had a lint for exactly this class (`backend/scripts/lock_lint.py`, rules
N1/N2), but it only knew `self._lock` and only matched `self.<sink>()` receivers, and it
was only ever pointed at `download_manager.py`. So the class was structurally invisible in
a file that used a bare module-level lock. This pins the extended scope:

  arm A  production `archive_db.py`, linted with
         `--name-lock _search_cache_lock --sink _search_gen_now` -> 0 hard.
  arm B  the same file with the nesting restored
         (`_search_gen_now_locked(search_tables)` -> `_search_gen_now(search_tables)`)
         -> exit 1 naming `N2 ... _search_gen_now`, so the gate can fail.

Arm B is generated in a temp directory from the production text: the production file is
only read, never written, and the mutation is the exact revert of the fix rather than a
synthetic snippet. The download-manager oracle (defaults unchanged) stays covered by
test_lock_lint.py.
"""
from __future__ import annotations

import subprocess
import sys
import tempfile
from pathlib import Path

BACKEND = Path(__file__).resolve().parents[1]
LINT = BACKEND / "scripts" / "lock_lint.py"
TARGET = BACKEND / "services" / "archive_db.py"

LOCK = "_search_cache_lock"
SINK = "_search_gen_now"
FIXED_CALL = "_search_gen_now_locked(search_tables)"
MUTANT_CALL = "_search_gen_now(search_tables)"


def _lint(path: Path) -> subprocess.CompletedProcess:
    return subprocess.run(
        [sys.executable, str(LINT), str(path), "--name-lock", LOCK, "--sink", SINK],
        capture_output=True, text=True, cwd=str(BACKEND), timeout=120,
    )


def test_search_cache_lock_is_clean_in_production():
    assert LINT.is_file() and TARGET.is_file()
    r = _lint(TARGET)
    assert r.returncode == 0, (
        "archive_db.py re-enters %s under its own hold (the search() deadlock class):\n%s\n%s"
        % (LOCK, r.stdout, r.stderr)
    )
    assert "hard violations (N1+N2+N4): 0" in r.stdout, r.stdout


def test_lint_goes_red_when_the_nesting_returns():
    src = TARGET.read_text(encoding="utf-8")
    assert src.count(FIXED_CALL) == 1, (
        "the publish-branch call site changed shape: expected exactly one %r, found %d. "
        "Re-read search() before trusting this gate." % (FIXED_CALL, src.count(FIXED_CALL))
    )

    tmp = Path(tempfile.mkdtemp(prefix="lock-lint-mutant-"))
    mutant = tmp / "archive_db_mutant.py"
    mutant.write_text(src.replace(FIXED_CALL, MUTANT_CALL, 1), encoding="utf-8", newline="\n")

    r = _lint(mutant)
    assert r.returncode == 1, (
        "the lint accepted the pre-fix nesting, so it cannot catch the regression it "
        "exists for:\n%s\n%s" % (r.stdout, r.stderr)
    )
    assert "N2 lock-taking call in holder: %s" % SINK in r.stdout, r.stdout
