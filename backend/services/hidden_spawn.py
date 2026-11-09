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
import os
import subprocess
import sys
import threading
from typing import Any

CREATE_NO_WINDOW = 0x08000000


def _windows() -> bool:
    return sys.platform == "win32"


# --- what did THIS process spawn? --------------------------------------------
# The watcher's `creation` signal is BOX-WIDE: a stutter DM that names a tree
# still says "this host made 86.7 processes/s", and the tree inherited the
# number. MEASURED 2026-11-09 (dm-be32044fbc66a01cb275): the daemon it accused
# spawns at most two children per 60 s tick, and nothing in its log could tell
# those two apart from the 86.7. This counter is that answer: one row per spawn,
# keyed by the executable AND the file:line that asked for it, read by
# `spawn_counts()` and logged per tick by background_server.
#
# Only spawns that come through this module are counted. yt-dlp's own internal
# `subprocess.Popen` calls bypass it (`__main_launcher__` swaps the class, not
# this wrapper), so a yt-dlp-heavy tree reads low here — say so when quoting.
_spawn_counts: dict[str, int] = {}
_spawn_lock = threading.Lock()


def _note_spawn(args: Any) -> None:
    """Count one spawn. Never raises: a counter must not break a spawn."""
    try:
        argv = args
        if isinstance(argv, (str, bytes)):
            program = os.path.basename(
                argv if isinstance(argv, str) else argv.decode("utf-8", "replace")
            )
        else:
            program = os.path.basename(str(list(argv)[0]))
        frame = sys._getframe(2)  # 0 = here, 1 = the wrapper, 2 = its caller
        site = f"{os.path.basename(frame.f_code.co_filename)}:{frame.f_lineno}"
        key = f"{program} <- {site}"
        with _spawn_lock:
            _spawn_counts[key] = _spawn_counts.get(key, 0) + 1
    except Exception:  # noqa: BLE001 - a counter must never break a spawn
        pass


def spawn_counts() -> dict[str, int]:
    """Snapshot of this process's spawns: ``"<exe> <- <file>:<line>" -> count``."""
    with _spawn_lock:
        return dict(_spawn_counts)


def reset_spawn_counts() -> None:
    """Clear the counter — a per-tick window, not a lifetime total."""
    with _spawn_lock:
        _spawn_counts.clear()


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
# The machine-cost ceiling the owner ordered (2026-11-07: "é pra tu mandar
# otimizar, nao parar"): every process this tree spawns runs inside this job, and
# the job may use at most this share of the WHOLE machine. It is a COST ceiling,
# never a work cap - the child still finishes its queue, it just cannot take the
# box while doing it. CpuRate is in hundredths of a percent (10000 = 100%).
_JobObjectCpuRateControlInformation = 15
JOB_OBJECT_CPU_RATE_CONTROL_ENABLE = 0x1
JOB_OBJECT_CPU_RATE_CONTROL_HARD_CAP = 0x4
# 40% of a 20-core box is 8 cores: enough that a transcribe pass is not slowed in
# any way the owner would notice, and small enough that the interactive session
# always has the rest. Set VODRIP_BG_CPU_PERCENT=0 to disable (a test harness
# measuring throughput needs the whole machine; production never does).
_DEFAULT_BG_CPU_PERCENT = 40
_job_handle: Any = None


class _JOBOBJECT_CPU_RATE_CONTROL_INFORMATION(ctypes.Structure):
    _fields_ = [
        ("ControlFlags", ctypes.c_uint32),
        ("CpuRate", ctypes.c_uint32),
    ]


def _cpu_ceiling_percent() -> int:
    """The job's ceiling as a percent of the machine (0 = no ceiling)."""
    raw = (os.environ.get("VODRIP_BG_CPU_PERCENT", "") or "").strip()
    if not raw:
        return _DEFAULT_BG_CPU_PERCENT
    try:
        value = int(float(raw))
    except ValueError:
        return _DEFAULT_BG_CPU_PERCENT
    return max(0, min(100, value))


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
        # The COST ceiling, attached to the same job so it travels with every
        # child this process ever spawns. Set AFTER the extended limits: a
        # single SetInformationJobObject call replaces one class only, so both
        # survive. Failure here must not lose the kill-on-close guarantee, so it
        # is silent and independent.
        pct = _cpu_ceiling_percent()
        if pct:
            rate = _JOBOBJECT_CPU_RATE_CONTROL_INFORMATION()
            rate.ControlFlags = (
                JOB_OBJECT_CPU_RATE_CONTROL_ENABLE
                | JOB_OBJECT_CPU_RATE_CONTROL_HARD_CAP
            )
            rate.CpuRate = pct * 100
            kernel32.SetInformationJobObject(
                ctypes.c_void_p(handle),
                _JobObjectCpuRateControlInformation,
                ctypes.byref(rate),
                ctypes.sizeof(rate),
            )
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
    _note_spawn(args)
    return subprocess.run(args, **kwargs(**kw))


# The supervisors' machine-session mutexes, named in ONE place because two
# processes need each: worker_server/background_server claim theirs, and the
# other side probes it before paying a spawn that would only exit at the same
# guard (app.py skips the daemon spawn entirely when its mutex is held).
WORKER_SERVER_MUTEX = r"Local\VOD.RIP.worker-server"
BACKGROUND_SERVER_MUTEX = r"Local\VOD.RIP.background-server"


def mutex_exists(name: str) -> bool:
    """True when the named machine-session mutex already exists.

    A PROBE, never a claim: it opens the object instead of creating it. A
    caller that used ``CreateMutexW`` to ask this question would END UP HOLDING
    a handle, keeping the object alive and making the real owner look alive
    forever (measured shape: `background_server` asking "is a supervisor up?").

    Used to skip a spawn that would only exit at its own guard. Anything
    unmeasurable answers False, so a broken probe never blocks real work.
    """
    if not _windows():
        return False
    try:
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.OpenMutexW.restype = ctypes.c_void_p
        kernel32.OpenMutexW.argtypes = [ctypes.c_uint32, ctypes.c_int, ctypes.c_wchar_p]
        kernel32.CloseHandle.argtypes = [ctypes.c_void_p]
        SYNCHRONIZE = 0x00100000
        handle = kernel32.OpenMutexW(SYNCHRONIZE, 0, name)
        if not handle:
            return False
        kernel32.CloseHandle(ctypes.c_void_p(handle))
        return True
    except Exception:  # noqa: BLE001 - a guard must never break a spawn
        return False


def Popen(args, detach: bool = False, **kw: Any):  # noqa: N802 - mirrors subprocess.Popen
    """Spawn hidden; adopt into the kill-on-close job unless ``detach``.

    ``detach=True`` is for MACHINE-SCOPED SINGLETONS — the background daemon and
    the archive worker supervisor. They are guarded by named session mutexes
    (``mutex_exists``), and the queue only advances while one of them is alive.
    Adopting them into this process's job made them children in practice:
    measured 2026-11-09 in backend/logs, the app reloads and the daemon
    restarts every 6-60 s, and each teardown closed the job and killed the
    supervisor + its ``archive_transcribe`` child + ffmpeg mid-fetch (job
    transcribe-twitch-2913431098: claimed 12:32:42Z, owner gone by 12:33:20Z,
    parked 3/3). Every ordinary child keeps the adopt guarantee.
    """
    proc = subprocess.Popen(args, **kwargs(**kw))
    _note_spawn(args)
    if not detach and kw.get("close_fds", True) is not False:
        adopt(proc)
    return proc


def call(args, **kw: Any):
    _note_spawn(args)
    return subprocess.call(args, **kwargs(**kw))


def check_call(args, **kw: Any):
    _note_spawn(args)
    return subprocess.check_call(args, **kwargs(**kw))


def check_output(args, **kw: Any):
    _note_spawn(args)
    return subprocess.check_output(args, **kwargs(**kw))
