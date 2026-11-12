"""The dev supervisor prunes DEAD-port logs and never its own.

Measured on this box 2026-11-10: backend/logs/ carried six `server-<port>.log`
files spanning 2026-08-07..2026-11-05 (ports 7911, 49477, 7898, 7899, 7897) while
the API actually serving :7897 wrote elsewhere. A stale per-port file answers
nothing for a defect happening now, and its Aug 7 lines read as today's - which
is a way to file a false claim, not just clutter.

Arms:
  1. a foreign port's file past retention is DELETED, its rotated sibling too;
  2. the CURRENT port's file is KEPT even when it is old (it is the log of the
     process about to write to it);
  3. a foreign port's file INSIDE retention is KEPT (a worktree instance that
     restarted an hour ago is still diagnosable);
  4. a non-server file in the same directory is untouched.
"""
from __future__ import annotations

import os
import sys
import time
from pathlib import Path

BACKEND_DIR = Path(__file__).resolve().parents[1]
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from dev_server import _LOG_RETENTION_SEC, _prune_dead_port_logs  # noqa: E402


def _touch(path: Path, age_sec: float) -> None:
    path.write_text("x\n", encoding="utf-8")
    stamp = time.time() - age_sec
    os.utime(path, (stamp, stamp))


def test_prunes_only_dead_and_stale_port_logs(tmp_path: Path) -> None:
    old = _LOG_RETENTION_SEC + 3600
    fresh = 3600.0
    dead_old = tmp_path / "server-7911.log"
    dead_old_rotated = tmp_path / "server-7911.log.2"
    current_old = tmp_path / "server-7897.log"
    dead_fresh = tmp_path / "server-7898.log"
    other = tmp_path / "worker.log"
    for f, age in (
        (dead_old, old),
        (dead_old_rotated, old),
        (current_old, old),
        (dead_fresh, fresh),
        (other, old),
    ):
        _touch(f, age)

    removed = _prune_dead_port_logs(tmp_path, keep_port=7897)

    assert set(removed) == {"server-7911.log", "server-7911.log.2"}, removed
    assert not dead_old.exists() and not dead_old_rotated.exists()
    # arm 2: the port about to write
    assert current_old.exists(), "the CURRENT port's log must survive its own prune"
    # arm 3: inside retention
    assert dead_fresh.exists(), "a foreign port inside the retention window must survive"
    # arm 4: not ours to touch
    assert other.exists(), "a non-server log must never be deleted by this prune"


def test_prune_is_a_no_op_on_a_missing_dir(tmp_path: Path) -> None:
    assert _prune_dead_port_logs(tmp_path / "nope", keep_port=7897) == []
