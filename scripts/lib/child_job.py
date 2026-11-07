"""Kill-on-close JOB OBJECT: no child survives THIS process, however it dies.

Measured 2026-11-07: `background_server.py` (pid 38772) kept writing 33.8 MB/s with its
parent already dead, and a `worker_server.py` (pid 35868) outlived its parent the same way.
An `atexit` hook and a `SIGTERM` handler are NOT enough — `taskkill /F` and a job cancel both
use `TerminateProcess`, which runs neither.

The OS-level answer is a job created with `JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE`: the last
handle to the job closes when this process dies by ANY means, and Windows kills everything
still in it. `adopt(proc)` puts a `subprocess.Popen` (or any object with `_handle`) in it.

The frozen backend carries its own copy (`backend/services/hidden_spawn.py`) because it
cannot import `scripts/`; this one serves the tools here.
"""

from __future__ import annotations

import ctypes
import os

JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE = 0x00002000
_JobObjectExtendedLimitInformation = 9
_job_handle = None


class _IO_COUNTERS(ctypes.Structure):
    _fields_ = [
        ("ReadOperationCount", ctypes.c_ulonglong),
        ("WriteOperationCount", ctypes.c_ulonglong),
        ("OtherOperationCount", ctypes.c_ulonglong),
        ("ReadTransferCount", ctypes.c_ulonglong),
        ("WriteTransferCount", ctypes.c_ulonglong),
        ("OtherTransferCount", ctypes.c_ulonglong),
    ]


class _JOBOBJECT_EXTENDED_LIMIT_INFORMATION(ctypes.Structure):
    _fields_ = [
        ("PerProcessUserTimeLimit", ctypes.c_int64),
        ("PerJobUserTimeLimit", ctypes.c_int64),
        ("LimitFlags", ctypes.c_uint32),
        ("MinimumWorkingSetSize", ctypes.c_size_t),
        ("MaximumWorkingSetSize", ctypes.c_size_t),
        ("ActiveProcessLimit", ctypes.c_uint32),
        ("Affinity", ctypes.c_size_t),
        ("PriorityClass", ctypes.c_uint32),
        ("SchedulingClass", ctypes.c_uint32),
        ("IoInfo", _IO_COUNTERS),
        ("ProcessMemoryLimit", ctypes.c_size_t),
        ("JobMemoryLimit", ctypes.c_size_t),
        ("PeakProcessMemoryUsed", ctypes.c_size_t),
        ("PeakJobMemoryUsed", ctypes.c_size_t),
    ]


def _windows() -> bool:
    return os.name == "nt"


def job():
    """The kill-on-close job this process owns, or None when unavailable."""
    global _job_handle
    if not _windows():
        return None
    if _job_handle is not None:
        return _job_handle or None
    try:
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        handle = kernel32.CreateJobObjectW(None, None)
        if not handle:
            _job_handle = False
            return None
        info = _JOBOBJECT_EXTENDED_LIMIT_INFORMATION()
        info.LimitFlags = JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
        if not kernel32.SetInformationJobObject(
            handle, _JobObjectExtendedLimitInformation, ctypes.byref(info), ctypes.sizeof(info)
        ):
            _job_handle = False
            return None
        kernel32._vodrip_job = handle
        _job_handle = kernel32
        return kernel32
    except Exception:  # noqa: BLE001 — a guard must never break a spawn
        _job_handle = False
        return None


def adopt(proc):
    """Put `proc` in the kill-on-close job so it cannot outlive this process."""
    k = job()
    if k is None or proc is None:
        return proc
    try:
        k.AssignProcessToJobObject(k._vodrip_job, int(proc._handle))
    except Exception:  # noqa: BLE001
        pass
    return proc
