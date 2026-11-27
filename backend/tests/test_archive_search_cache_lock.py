"""A search whose results fit the cache must RETURN, not deadlock on its own lock.

Measured 2026-10-25. `search()` held `_search_cache_lock` to compare generations and
publish atomically, then called `_search_gen_now()`, which acquires the same lock again.
That lock is a plain `threading.Lock` (not an RLock), so reaching the publish branch was
a deterministic self-deadlock - every non-semantic search with <= 400 hits, which is
every ordinary query. It surfaced as "pytest collection hangs", because
`archive_db._run_module_selfcheck()` calls `search()` at import time; the collection was
never slow, it was parked on a lock held by its own thread.

The regression is consumer-visible on purpose: it runs the PUBLIC `search()` through a
bounded subprocess (`search_publish_child.py`) instead of asserting on internals, so the
test fails by TIMEOUT if the nesting comes back, and a refactor that keeps the lock
semantics but changes the helper names still has to keep the call returning.

`conftest.py` now defaults `VODRIP_ARCHIVE_SELFCHECK=0`; the DB-backed
self-check's coverage is owned by `test_archive_selfcheck_optin.py`, which
opts in on a scratch DB. The child here still sets it to 0, because it
isolates the publish path and must not pay an unrelated DB cost to prove a
lock does not nest.
"""
from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

from services.hidden_spawn import no_window_kwargs

BACKEND = Path(__file__).resolve().parents[1]
CHILD = Path(__file__).with_name("search_publish_child.py")

# Generous: the child needs no database and finishes in well under a second. This bound
# exists to turn "parked forever" into a failed test, not to measure performance.
BOUND_S = 60.0


def test_search_cache_publish_path_returns_instead_of_deadlocking():
    env = dict(os.environ)
    env["VODRIP_ARCHIVE_SELFCHECK"] = "0"   # isolated publish path; see the module docstring
    env["ARCHIVE_DB_BACKEND"] = str(BACKEND)
    env["ARCHIVE_DB_SRC"] = str(BACKEND / "services" / "archive_db.py")

    try:
        proc = subprocess.run(
            [sys.executable, str(CHILD)],
            capture_output=True, text=True, timeout=BOUND_S, env=env, cwd=str(BACKEND),
            **no_window_kwargs(),
        )
    except subprocess.TimeoutExpired:
        raise AssertionError(
            "search() did not return within %.0fs: the cache-publish branch is deadlocking "
            "on _search_cache_lock again (nested acquire of a non-reentrant lock)" % BOUND_S
        )

    assert proc.returncode == 0, (
        "child failed rc=%d\nstdout=%s\nstderr=%s"
        % (proc.returncode, proc.stdout[-2000:], proc.stderr[-2000:])
    )
    assert "SEARCH_OK" in proc.stdout, "child printed no SEARCH_OK marker: %r" % proc.stdout
