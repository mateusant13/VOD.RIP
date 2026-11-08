"""Console-hidden subprocess wrappers — the single spawn path for backends.

On Windows a console child -- ffmpeg, nvidia-smi, tasklist, powershell, node,
python -m pip -- allocates a console. On a box where Windows Terminal is the
default terminal host that allocation PAINTS a tab, steals the foreground and
dies sub-second (owner complaints 2026-11-07: painted windows from run.py).
``CREATE_NO_WINDOW`` alone is not enough there: the console is still allocated,
so every spawn also carries a ``STARTUPINFO`` with ``STARTF_USESHOWWINDOW`` and
``SW_HIDE``.

POSIX has no such window, so every wrapper there is a thin pass-through.

Callers keep the plain ``subprocess`` keyword API::

    from services.hidden_spawn import run
    out = run(["nvidia-smi", "-L"], capture_output=True, text=True)

A ``creationflags`` the caller passes is OR-ed with ``CREATE_NO_WINDOW`` rather
than replaced, so ``CREATE_NEW_PROCESS_GROUP`` keeps working.
"""
from __future__ import annotations

import ctypes
import subprocess
import sys
from typing import Any

CREATE_NO_WINDOW = 0x08000000


def _windows() -> bool:
    return sys.platform == "win32"


def startupinfo() -> Any:
    """A ``STARTUPINFO`` that keeps the child's console hidden, or None."""
    if not _windows():
        return None
    info = subprocess.STARTUPINFO()
    info.dwFlags |= subprocess.STARTF_USESHOWWINDOW
    info.wShowWindow = subprocess.SW_HIDE
    return info


def kwargs(**overrides: Any) -> dict[str, Any]:
    """Hidden-spawn kwargs, with ``overrides`` merged in.

    ``overrides["creationflags"]`` is OR-ed onto ``CREATE_NO_WINDOW``; every
    other override simply wins over the default.
    """
    if not _windows():
        return dict(overrides)
    flags = int(overrides.pop("creationflags", 0) or 0)
    merged: dict[str, Any] = {
        "creationflags": flags | CREATE_NO_WINDOW,
        "startupinfo": startupinfo(),
    }
    merged.update(overrides)
    return merged


# --- children must not outlive us ---------------------------------------------
# Measured 2026-11-07: `background_server.py` (pid 38772) was still writing 33.8 MB/s
# with its parent already dead, and its `worker_server.py` child survived the same way
# (pid 35868, orphaned when the job that started it was killed). On Windows a caught
# signal is not the answer -- `TerminateProcess`, which is what `taskkill /F` and a job
# cancel both use, runs no handler and no atexit. The OS-level answer is a JOB OBJECT:
# a job created with JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE kills every process in it when
# the last handle closes, and that handle closes when THIS process dies by any means.
JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE = 0x00002000
_JobObjectExtendedLimitInformation = 9
_JobObjectCpuRateControlInformation = 15
JOB_OBJECT_CPU_RATE_CONTROL_ENABLE = 0x1
JOB_OBJECT_CPU_RATE_CONTROL_HARD_CAP = 0x4
_job_handle: Any = None


class _JOBOBJECT_CPU_RATE_CONTROL_INFORMATION(ctypes.Structure):
    # Windows SDK: DWORD ControlFlags + a union of {CpuRate | Weight | MinRate/MaxRate}
    # = 8 bytes. Anything larger is rejected with ERROR_BAD_LENGTH (24), measured.
    _fields_ = [
        ("ControlFlags", ctypes.c_uint32),
        ("CpuRate", ctypes.c_uint32),      # hundredths of a percent: 4000 = 40 %
    ]


def _cpu_cap_percent() -> int:
    """The CPU share this app's children may take, from the environment.

    Owner order 2026-11-08 (via the watcher DM): *"o teto tem que vir do lado
    que gasta"* — a project's processes are protected by the house governor, so
    the ceiling has to be self-imposed. 40 % of the box is the default; ``0``
    disables the cap entirely (old behaviour).
    """
    import os

    raw = (os.environ.get("VODRIP_JOB_CPU_PERCENT") or "40").strip()
    try:
        return max(0, min(100, int(float(raw))))
    except ValueError:
        return 40


def _apply_cpu_cap(kernel32: Any, job: Any) -> None:
    """Hard-cap the job's CPU share (children inherit it)."""
    percent = _cpu_cap_percent()
    if percent <= 0:
        return
    info = _JOBOBJECT_CPU_RATE_CONTROL_INFORMATION()
    info.ControlFlags = JOB_OBJECT_CPU_RATE_CONTROL_ENABLE | JOB_OBJECT_CPU_RATE_CONTROL_HARD_CAP
    info.CpuRate = percent * 100
    kernel32.SetInformationJobObject(
        ctypes.c_void_p(job), _JobObjectCpuRateControlInformation,
        ctypes.byref(info), ctypes.sizeof(info),
    )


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


def _job() -> Any:
    """The kill-on-close job this process owns, or None when unavailable."""
    global _job_handle
    if not _windows():
        return None
    if _job_handle is not None:
        return _job_handle
    try:
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        # HANDLE is 64-bit: without a restype ctypes truncates the job handle to
        # a 32-bit int and EVERY later call on it fails with ERROR_INVALID_HANDLE.
        # Measured 2026-11-08: IsProcessInJob said the child was NOT in the job,
        # so the kill-on-close guarantee below had never held.
        kernel32.CreateJobObjectW.restype = ctypes.c_void_p
        kernel32.SetInformationJobObject.argtypes = [
            ctypes.c_void_p, ctypes.c_int, ctypes.c_void_p, ctypes.c_uint32,
        ]
        kernel32.AssignProcessToJobObject.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
        handle = kernel32.CreateJobObjectW(None, None)
        if not handle:
            _job_handle = False
            return None
        info = _JOBOBJECT_EXTENDED_LIMIT_INFORMATION()
        info.LimitFlags = JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
        ok = kernel32.SetInformationJobObject(
            ctypes.c_void_p(handle),
            _JobObjectExtendedLimitInformation,
            ctypes.byref(info),
            ctypes.sizeof(info),
        )
        if not ok:
            _job_handle = False
            return None
        try:
            _apply_cpu_cap(kernel32, handle)
        except Exception:  # noqa: BLE001 — a missing cap must not break spawning
            pass
        _job_handle = kernel32
        _job_handle._vodrip_job = handle  # type: ignore[attr-defined]
        return _job_handle
    except Exception:  # noqa: BLE001 — a guard must never break a spawn
        _job_handle = False
        return None


def adopt(proc: Any) -> Any:
    """Put `proc` in the kill-on-close job so it cannot outlive this process."""
    job = _job()
    if job is None or proc is None:
        return proc
    try:
        job.AssignProcessToJobObject(
            ctypes.c_void_p(job._vodrip_job),  # noqa: SLF001
            ctypes.c_void_p(int(proc._handle)),
        )
    except Exception:  # noqa: BLE001
        pass
    return proc


def run(args, **kw: Any):
    return subprocess.run(args, **kwargs(**kw))


def Popen(args, **kw: Any):  # noqa: N802 - mirrors subprocess.Popen
    proc = subprocess.Popen(args, **kwargs(**kw))
    if kw.get("close_fds", True) is not False:
        adopt(proc)
    return proc


def call(args, **kw: Any):
    return subprocess.call(args, **kwargs(**kw))


def check_call(args, **kw: Any):
    return subprocess.check_call(args, **kwargs(**kw))


def check_output(args, **kw: Any):
    return subprocess.check_output(args, **kwargs(**kw))
