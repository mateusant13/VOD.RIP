"""F5: every kill verifies process identity first — shutdown included.

``kill_child_processes`` used to pass a ``trusted`` flag to ``_kill_pid`` that
skipped ``_pid_looks_like_ffmpeg`` entirely: a PID recorded at spawn time that
the OS had since recycled onto an unrelated process was killed on shutdown.
These tests drive both paths with recorders, so no real process is signalled.
"""

from __future__ import annotations

import inspect
import subprocess as sp

import pytest

from services import os_services as oss


class _KillRecorder:
    """Records every kill attempt instead of touching the OS."""

    def __init__(self) -> None:
        self.commands: list[list[str]] = []
        self.kills: list[tuple[int, int]] = []

    def run(self, cmd, **kwargs):
        self.commands.append(list(cmd))
        return sp.CompletedProcess(cmd, 0, "", "")

    def kill(self, pid, sig):
        self.kills.append((pid, sig))

    @property
    def killed_pids(self) -> list[str]:
        return [cmd[-1] for cmd in self.commands]


@pytest.fixture(autouse=True)
def _clean_tracking():
    """Isolate the module-level tracked-PID set from other test modules."""
    with oss._CHILD_PIDS_LOCK:
        saved = set(oss._CHILD_PIDS)
        oss._CHILD_PIDS.clear()
    try:
        yield
    finally:
        with oss._CHILD_PIDS_LOCK:
            oss._CHILD_PIDS.clear()
            oss._CHILD_PIDS.update(saved)


@pytest.fixture
def rec(monkeypatch) -> _KillRecorder:
    """Route both kill paths (POSIX os.kill, Windows taskkill) to a recorder."""
    recorder = _KillRecorder()
    monkeypatch.setattr(oss.subprocess, "run", recorder.run)
    monkeypatch.setattr(oss.os, "kill", recorder.kill)
    # Pin the Windows branch so the assertion is the same on every platform.
    monkeypatch.setattr(oss, "is_windows", lambda: True)
    return recorder


def test_recycled_pid_is_not_killed(monkeypatch, rec):
    """Recorded PID whose identity no longer matches is left alone."""
    monkeypatch.setattr(oss, "_pid_looks_like_ffmpeg", lambda pid: False)
    oss.register_child_pid(4242)

    oss.kill_child_processes()

    assert rec.commands == []
    assert rec.kills == []


def test_matching_pid_is_killed(monkeypatch, rec):
    """Recorded PID that still looks like our ffmpeg is killed."""
    monkeypatch.setattr(oss, "_pid_looks_like_ffmpeg", lambda pid: pid == 4242)
    oss.register_child_pid(4242)

    oss.kill_child_processes()

    assert rec.killed_pids == ["4242"]
    assert rec.kills == []


def test_register_unregister_leaves_no_tracked_pid():
    oss.register_child_pid(5555)
    assert 5555 in oss._CHILD_PIDS

    oss.unregister_child_pid(5555)
    assert oss._CHILD_PIDS == set()


def test_kill_pid_has_no_trusted_bypass():
    """The identity check must be unconditional: no ``trusted`` escape hatch."""
    assert "trusted" not in inspect.signature(oss._kill_pid).parameters
