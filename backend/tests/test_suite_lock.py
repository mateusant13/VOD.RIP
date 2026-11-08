"""One pytest session per temp root, or the two of them wipe each other's scratch.

Measured 2026-11-08 with two suites running at once: `test_archive_enrich_v2`
raised `FileNotFoundError: ...archive-enrich-v2-*/transcribe-1.mp4` because its
module-level `mkdtemp` lives under the shared temp root and the OTHER session's
end-of-session wipe deleted it mid-test — three of eight failures in that slice,
all green when the file ran alone.

The lock is a plain O_EXCL file holding the holder's pid, so these arms are
deterministic: no threads, no sleeps longer than 0.2 s.
"""
from __future__ import annotations

import importlib.util
import os
import pathlib

# The lock lives in the ROOTDIR conftest (backend/conftest.py). `import conftest`
# resolves to this directory's conftest under pytest's import mode, so load the
# file by path under its own name.
_ROOT_CONFTEST = pathlib.Path(__file__).resolve().parents[1] / "conftest.py"
_spec = importlib.util.spec_from_file_location("vodrip_root_conftest", _ROOT_CONFTEST)
conftest = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(conftest)


def _write_lock(pid: int) -> None:
    conftest._SUITE_LOCK.write_text("%d 0\n" % pid)


def test_a_held_lock_is_not_taken_and_says_why(capsys):
    conftest._SUITE_LOCK.write_text("%d 0\n" % os.getpid())  # a LIVE holder
    try:
        assert conftest._acquire_suite_lock(wait_s=0.2) is False
        out = capsys.readouterr().out
        assert "still holds" in out and "running anyway" in out, (
            "the wait must report itself: a silent wait is indistinguishable "
            "from a hang. got: %r" % out
        )
    finally:
        conftest._SUITE_LOCK.unlink()


def test_a_dead_holders_lock_is_taken_over(monkeypatch):
    dead = _dead_pid()
    _write_lock(dead)
    assert conftest._acquire_suite_lock(wait_s=2.0) is True
    try:
        assert conftest._SUITE_LOCK.read_text().split()[0] == str(os.getpid())
    finally:
        conftest._release_suite_lock()
    assert not conftest._SUITE_LOCK.exists(), "release must remove the file"


def test_release_without_a_lock_is_a_no_op():
    conftest._suite_lock_held = False
    conftest._release_suite_lock()  # must not raise, must not create anything
    assert not conftest._SUITE_LOCK.exists()


def _dead_pid() -> int:
    """A pid that is certainly not running: a child we already reaped.

    Through `hidden_spawn.Popen`, never bare `subprocess`: a spawn without
    CREATE_NO_WINDOW allocates a console and paints a window on the owner's
    desktop, and a test is not exempt from that rule.
    """
    import sys

    from services import hidden_spawn

    proc = hidden_spawn.Popen([sys.executable, "-c", "pass"])
    proc.wait()
    return proc.pid
