"""The backfill lock must honour a DEAD holder's pid, not just its age.

MEASURED 2026-11-11: a dev reload killed a backfill holder mid-pass. Its lock
file stayed, every later `backfill_missing` returned 0 on `FileExistsError`,
and the caller (`app.py` `_embed_backfill_guarded`) read that as an empty
queue and broke its loop for the whole boot - the embedding index sat frozen
while the file named a pid that no longer existed.

Both arms are proven at the real callback (`archive_embed._acquire_backfill_lock`):
  * dead holder  -> lock taken, stale file removed;
  * live holder  -> lock refused (`None`), live file untouched.
A third arm pins the sentinel: contention returns -1, never 0.
"""

import os
import subprocess
import sys
import time
from pathlib import Path

import pytest

BACKEND = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(BACKEND))


@pytest.fixture()
def lock(tmp_path, monkeypatch):
    from services import archive_embed

    path = tmp_path / "archive.db.embed-backfill.lock"
    monkeypatch.setattr(archive_embed, "_backfill_lock_path", lambda: path)
    return archive_embed, path


def _dead_pid() -> int:
    proc = subprocess.Popen(
        [sys.executable, "-c", "pass"],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    proc.wait(timeout=30)
    return proc.pid


def test_dead_holder_lock_is_cleared_and_taken(lock):
    embed, path = lock
    path.write_text(str(_dead_pid()), encoding="utf-8")
    # Fresh mtime: the 900 s age rule cannot be what clears it here.
    os.utime(path, None)

    taken = embed._acquire_backfill_lock()

    assert taken == path, "a dead holder must not keep the queue"
    assert embed._lock_holder_is_dead(path) is False  # we are the holder now
    assert path.read_text(encoding="utf-8") == str(os.getpid())
    embed._release_backfill_lock(taken)
    assert not path.exists()


def test_live_holder_lock_is_respected(lock):
    embed, path = lock
    path.write_text(str(os.getppid()), encoding="utf-8")  # the pytest parent
    os.utime(path, None)

    assert embed._acquire_backfill_lock() is None
    assert path.read_text(encoding="utf-8") == str(os.getppid())


def test_contention_is_not_an_empty_queue(lock, monkeypatch):
    embed, path = lock
    path.write_text(str(os.getppid()), encoding="utf-8")
    assert embed.backfill_missing(min_missing=1, max_segments=1) == -1


def test_unreadable_lock_falls_back_to_age(lock):
    embed, path = lock
    path.write_text("", encoding="utf-8")
    os.utime(path, (time.time() - 10_000, time.time() - 10_000))

    taken = embed._acquire_backfill_lock()

    assert taken == path
    embed._release_backfill_lock(taken)
