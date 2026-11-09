"""The priority classes are REAL, not a call somebody made.

MEASURED 2026-11-09: on the quiet box the warm preview gate answered in
303-360 ms; on the same build at 93.4 % CPU busy all 24 arms missed (first
frame 709-13317 ms). Nothing in the tree set a priority class, so the archive's
ffmpeg pulls and the API that serves `/api/preview/*` queued as equals.

`hidden_spawn.background_flags()` / `raise_api_priority()` are the two sides of
that fix. A test that only asserts "the call happened" would pass on a tree
where Windows silently kept NORMAL, so every arm here SPAWNS A REAL CHILD and
reads the class back from the kernel with `GetPriorityClass`.
"""

from __future__ import annotations

import ctypes
import os
import subprocess
import sys
import time
from pathlib import Path

import pytest

BACKEND = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(BACKEND))

from services import hidden_spawn  # noqa: E402

SLEEPER = [sys.executable, "-c", "import time; time.sleep(60)"]

win_only = pytest.mark.skipif(
    sys.platform != "win32", reason="priority classes exist only on Windows"
)


def _kill(proc) -> None:
    try:
        proc.kill()
        proc.wait(timeout=10)
    except Exception:  # noqa: BLE001 - cleanup must never fail the test
        pass


def _set_own_class(flags: int) -> None:
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.GetCurrentProcess.restype = ctypes.c_void_p
    kernel32.SetPriorityClass.argtypes = [ctypes.c_void_p, ctypes.c_uint32]
    kernel32.SetPriorityClass(ctypes.c_void_p(kernel32.GetCurrentProcess()), flags)


@win_only
def test_background_child_is_really_below_normal(monkeypatch):
    """OpenProcess + GetPriorityClass on a live child: BELOW_NORMAL, not NORMAL."""
    monkeypatch.delenv("VODRIP_NO_PRIORITY", raising=False)
    proc = hidden_spawn.Popen(SLEEPER, creationflags=hidden_spawn.background_flags())
    try:
        assert hidden_spawn.priority_class_of(proc.pid) == subprocess.BELOW_NORMAL_PRIORITY_CLASS
    finally:
        _kill(proc)


@win_only
def test_no_priority_env_disables_the_child_flag(monkeypatch):
    """VODRIP_NO_PRIORITY=1 is the honest A/B arm: the flag is not applied.

    conftest cages THIS process (IDLE when the owner is at the keyboard,
    BELOW_NORMAL otherwise), and a child inherits its parent's class — so the
    arm is pinned by giving the parent NORMAL first and asserting the child
    comes back NORMAL, i.e. the flag really was the only lever.
    """
    monkeypatch.setenv("VODRIP_NO_PRIORITY", "1")
    assert hidden_spawn.background_flags() == 0
    assert hidden_spawn.background_flags(subprocess.CREATE_NEW_PROCESS_GROUP) == (
        subprocess.CREATE_NEW_PROCESS_GROUP
    )
    before = hidden_spawn.priority_class_of(os.getpid())
    _set_own_class(subprocess.NORMAL_PRIORITY_CLASS)
    proc = None
    try:
        proc = hidden_spawn.Popen(SLEEPER, creationflags=hidden_spawn.background_flags())
        assert hidden_spawn.priority_class_of(proc.pid) == subprocess.NORMAL_PRIORITY_CLASS
    finally:
        if proc is not None:
            _kill(proc)
        if before is not None:
            _set_own_class(before)


@win_only
def test_api_self_raise_is_above_normal_and_disablable(monkeypatch):
    """The API's own class, read back from the kernel, then restored."""
    monkeypatch.delenv("VODRIP_NO_PRIORITY", raising=False)
    before = hidden_spawn.priority_class_of(os.getpid())
    try:
        assert hidden_spawn.raise_api_priority() is True
        assert (
            hidden_spawn.priority_class_of(os.getpid())
            == subprocess.ABOVE_NORMAL_PRIORITY_CLASS
        )
    finally:
        if before is not None:
            _set_own_class(before)
    monkeypatch.setenv("VODRIP_NO_PRIORITY", "1")
    assert hidden_spawn.raise_api_priority() is False
    assert hidden_spawn.priority_class_of(os.getpid()) == before


@win_only
def test_keeper_restores_the_class_after_a_demotion(monkeypatch):
    """One raise is not enough: something outside the tree demotes the API.

    MEASURED 2026-11-09: a process that set itself ABOVE_NORMAL read 0x8000 at
    t=0 and BELOW_NORMAL at t=1 s. The keeper is what makes the class survive
    that, so this arm demotes the process on purpose and waits for the repair.
    """
    monkeypatch.delenv("VODRIP_NO_PRIORITY", raising=False)
    before = hidden_spawn.priority_class_of(os.getpid())
    try:
        assert hidden_spawn.raise_api_priority() is True
        _set_own_class(subprocess.BELOW_NORMAL_PRIORITY_CLASS)
        deadline = time.time() + 10
        while (
            time.time() < deadline
            and hidden_spawn.priority_class_of(os.getpid())
            != subprocess.ABOVE_NORMAL_PRIORITY_CLASS
        ):
            time.sleep(0.2)
        assert (
            hidden_spawn.priority_class_of(os.getpid())
            == subprocess.ABOVE_NORMAL_PRIORITY_CLASS
        )
    finally:
        if before is not None:
            _set_own_class(before)
