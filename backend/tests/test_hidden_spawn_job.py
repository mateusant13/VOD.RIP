"""The spawn funnel's Windows Job Object: membership, the CPU ceiling, kill-on-close.

Measured 2026-11-08 (watcher DM naming this tree as the stutter's top producer):
the job handle was created with `CreateJobObjectW` and no `restype`, so ctypes
truncated the 64-bit HANDLE to 32 bits and EVERY later call on it failed with
ERROR_INVALID_HANDLE. `IsProcessInJob` reported the child as NOT in the job: the
"children must not outlive us" guarantee had never held, and the CPU ceiling the
owner ordered had nothing to attach to.

These tests are the gate for that: they do not measure that a heavy workload is
slowed (that is the receipt's job, on this box, before/after) — they assert the
MECHANISM is actually attached, which is what silently was not.
"""
from __future__ import annotations

import ctypes
import os
import sys
from pathlib import Path

import pytest

BACKEND = Path(__file__).resolve().parents[1]
if str(BACKEND) not in sys.path:
    sys.path.insert(0, str(BACKEND))

pytestmark = pytest.mark.skipif(sys.platform != "win32", reason="Job Objects are Windows-only")

SLEEPER = [sys.executable, "-c", "import time; time.sleep(5)"]


def _kernel32():
    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    k32.CreateJobObjectW.restype = ctypes.c_void_p
    k32.OpenProcess.restype = ctypes.c_void_p
    k32.OpenProcess.argtypes = [ctypes.c_uint32, ctypes.c_int, ctypes.c_uint32]
    return k32


def test_the_job_handle_is_wide_enough_to_be_usable():
    """A truncated HANDLE makes every later call fail; prove the width."""
    from services import hidden_spawn

    job = hidden_spawn._job()
    assert job is not None, "no job object could be created"
    handle = job._vodrip_job  # noqa: SLF001
    assert handle, "job handle is null"
    # A 32-bit-truncated handle breaks here with ERROR_INVALID_HANDLE (6).
    k32 = _kernel32()
    info = hidden_spawn._JOBOBJECT_EXTENDED_LIMIT_INFORMATION()
    ok = k32.QueryInformationJobObject(
        ctypes.c_void_p(handle), 9, ctypes.byref(info), ctypes.sizeof(info), None
    )
    assert ok, f"QueryInformationJobObject failed (err {ctypes.get_last_error()})"


def test_a_spawned_child_is_a_member_of_the_job():
    from services import hidden_spawn

    proc = hidden_spawn.Popen(SLEEPER)
    try:
        job = hidden_spawn._job()
        k32 = _kernel32()
        h = k32.OpenProcess(0x1000, False, proc.pid)  # PROCESS_QUERY_LIMITED_INFORMATION
        assert h, "could not open the child"
        inside = ctypes.c_int(0)
        ok = k32.IsProcessInJob(
            ctypes.c_void_p(h), ctypes.c_void_p(job._vodrip_job),  # noqa: SLF001
            ctypes.byref(inside),
        )
        assert ok and inside.value, (
            "the child is NOT in the job: kill-on-close and the CPU ceiling do not apply"
        )
    finally:
        proc.kill()
        proc.wait(timeout=15)


def _cpu_rate(job) -> tuple[int, int]:
    from services import hidden_spawn

    k32 = _kernel32()
    info = hidden_spawn._JOBOBJECT_CPU_RATE_CONTROL_INFORMATION()
    ok = k32.QueryInformationJobObject(
        ctypes.c_void_p(job._vodrip_job),  # noqa: SLF001
        15,  # JobObjectCpuRateControlInformation
        ctypes.byref(info),
        ctypes.sizeof(info),
        None,
    )
    assert ok, f"QueryInformationJobObject(cpu rate) failed (err {ctypes.get_last_error()})"
    return info.ControlFlags, info.CpuRate


def test_the_job_carries_the_declared_cpu_ceiling(monkeypatch):
    """The cost ceiling the owner ordered must be ON the job, not in a comment.

    A ceiling that is declared and never attached is exactly how this tree kept
    being the stutter's top producer with a docstring claiming otherwise.
    """
    from services import hidden_spawn

    monkeypatch.delenv("VODRIP_BG_CPU_PERCENT", raising=False)
    monkeypatch.setattr(hidden_spawn, "_job_handle", None, raising=False)
    job = hidden_spawn._job()
    assert job is not None
    flags, rate = _cpu_rate(job)
    assert flags & hidden_spawn.JOB_OBJECT_CPU_RATE_CONTROL_ENABLE, flags
    assert flags & hidden_spawn.JOB_OBJECT_CPU_RATE_CONTROL_HARD_CAP, flags
    assert rate == hidden_spawn._DEFAULT_BG_CPU_PERCENT * 100, rate


def test_zero_disables_the_ceiling(monkeypatch):
    """A harness measuring raw throughput needs the machine; 0 must really mean 0."""
    from services import hidden_spawn

    monkeypatch.setenv("VODRIP_BG_CPU_PERCENT", "0")
    monkeypatch.setattr(hidden_spawn, "_job_handle", None, raising=False)
    job = hidden_spawn._job()
    assert job is not None
    flags, _rate = _cpu_rate(job)
    assert not (flags & hidden_spawn.JOB_OBJECT_CPU_RATE_CONTROL_ENABLE), flags
