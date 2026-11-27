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

import logging

logger = logging.getLogger(__name__)


import ctypes
import os
import subprocess
import sys
import threading
import time
from typing import Any, Optional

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
    except Exception as _swallowed:  # noqa: BLE001 - a counter must never break a spawn
        logger.debug("spawn counter skipped: %s", _swallowed)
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


def no_window_kwargs(**overrides: Any) -> dict[str, Any]:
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


# --- priority classes: the two sides of a busy box ---------------------------
# MEASURED 2026-11-09 15:15, box 93.4 % CPU busy (the owner's NORMAL condition:
# he games and streams while this tree runs): all 24 warm preview arms missed
# the owner's contract (first frame 709-13317 ms against a 400 ms budget), while
# the SAME tree answered in 303-360 ms on the quiet box at 15:0x. Nothing in
# this tree set a priority class, so the archive daemon's ffmpeg pulls and the
# API that serves `/api/preview/*` queued as EQUALS for the CPU.
#
# The rule, in ONE place — two classes, nothing else:
#   * archive/background work — background_server, the archive worker
#     supervisor, worker_server's transcribe child and every ffmpeg pull under
#     it — runs at BELOW_NORMAL (0x00004000,
#     `subprocess.BELOW_NORMAL_PRIORITY_CLASS`). NOT IDLE (0x00000040): an IDLE
#     thread only gets a CPU when nothing else wants one, so on a 93 %-busy box
#     the archive would stop for as long as the owner keeps playing.
#   * the API process that serves `/api/preview/*` runs at ABOVE_NORMAL
#     (0x00008000, `subprocess.ABOVE_NORMAL_PRIORITY_CLASS`).
# Never HIGH (0x00000080) or REALTIME (0x00000100): those starve input and the
# owner's foreground game — the exact thing this protects.
#
# The background class travels in the CHILD's creationflags, so the kernel
# applies it at CreateProcess: the child never spends its first milliseconds at
# NORMAL, and its own children (ffmpeg) inherit the class. A spawn that does not
# pass a class flag inherits its parent's, which is why the app's two-stage
# orphan launcher needs nothing extra: it is born BELOW_NORMAL and the
# supervisor it orphans inherits that.
# VODRIP_NO_PRIORITY=1 returns every flag untouched and skips the self-raise —
# that is the honest A/B arm, not a production code path.
_BELOW_NORMAL = getattr(subprocess, "BELOW_NORMAL_PRIORITY_CLASS", 0x00004000)
_ABOVE_NORMAL = getattr(subprocess, "ABOVE_NORMAL_PRIORITY_CLASS", 0x00008000)
_PROCESS_QUERY_LIMITED_INFORMATION = 0x1000


def priority_disabled() -> bool:
    """True when ``VODRIP_NO_PRIORITY=1`` asks for an unprioritised tree."""
    return (os.environ.get("VODRIP_NO_PRIORITY", "") or "").strip() == "1"


def background_flags(flags: int = 0) -> int:
    """Creationflags for archive/background work: ``flags`` plus BELOW_NORMAL.

    Every background spawn site calls this. No-op on POSIX (the caller's
    ``nice`` is the OS's business, not ours) and when
    ``VODRIP_NO_PRIORITY=1``.
    """
    if not _windows() or priority_disabled():
        return flags
    return int(flags) | _BELOW_NORMAL


def _set_own_class(cls: int) -> bool:
    """Set THIS process's Windows priority class. True when the kernel took it."""
    try:
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.GetCurrentProcess.restype = ctypes.c_void_p
        kernel32.SetPriorityClass.argtypes = [ctypes.c_void_p, ctypes.c_uint32]
        kernel32.SetPriorityClass.restype = ctypes.c_int
        # The pseudo-handle must NOT be closed, and it must be read through a
        # c_void_p restype: ctypes truncates an undeclared handle to 32 bits.
        handle = kernel32.GetCurrentProcess()
        return bool(kernel32.SetPriorityClass(ctypes.c_void_p(handle), cls))
    except Exception:  # noqa: BLE001 — a hint must never break startup
        return False


# How often the keeper re-reads the class. 2 s: a demotion that lasts longer
# than one preview click is the failure this prevents, and GetPriorityClass on
# our own pseudo-handle is ~1 µs, so the cost is unmeasurable.
_PRIORITY_KEEP_S = 2.0
_priority_keeper_started = False
_priority_keeper_lock = threading.Lock()


def raise_api_priority() -> bool:
    """Put THIS process — the API that serves ``/api/preview/*`` — at ABOVE_NORMAL.

    One call at API startup. Returns True only when the kernel accepted the
    class, so a test can assert the fact instead of trusting the call.

    It also starts a KEEPER thread, because ONE raise does not survive. MEASURED
    2026-11-09: a process that set itself ABOVE_NORMAL read 0x8000 at t=0 and
    BELOW_NORMAL at t=1 s — something outside the tree demoted it (the agent
    harness does this to every child it spawns; the tree's own governor used to
    demote the API on its tick, see resource_governor). The class is therefore
    re-asserted every ``_PRIORITY_KEEP_S`` seconds for as long as the API runs:
    the owner's click must not lose its class to whatever demoted it last.
    """
    if not _windows() or priority_disabled():
        return False
    raised = _set_own_class(_ABOVE_NORMAL)
    _start_priority_keeper()
    return raised


def _start_priority_keeper() -> None:
    """Re-assert ABOVE_NORMAL forever. Idempotent, never raises."""
    global _priority_keeper_started
    with _priority_keeper_lock:
        if _priority_keeper_started:
            return
        _priority_keeper_started = True

    def _keep() -> None:
        while True:
            try:
                if priority_class_of(os.getpid()) != _ABOVE_NORMAL:
                    _set_own_class(_ABOVE_NORMAL)
            except Exception as _swallowed:  # noqa: BLE001 — a keeper must never die
                logger.debug("priority keeper skipped: %s", _swallowed)
                pass
            time.sleep(_PRIORITY_KEEP_S)

    threading.Thread(target=_keep, name="priority-keeper", daemon=True).start()



def priority_class_of(pid: int) -> Optional[int]:
    """The Windows priority class of ``pid``, or None when unreadable.

    A PROBE for tests and diagnostics: ``GetPriorityClass`` on a fresh handle
    opened with the narrowest right that answers it.
    """
    if not _windows():
        return None
    try:
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.OpenProcess.restype = ctypes.c_void_p
        kernel32.OpenProcess.argtypes = [ctypes.c_uint32, ctypes.c_int, ctypes.c_uint32]
        kernel32.GetPriorityClass.argtypes = [ctypes.c_void_p]
        kernel32.GetPriorityClass.restype = ctypes.c_uint32
        kernel32.CloseHandle.argtypes = [ctypes.c_void_p]
        handle = kernel32.OpenProcess(_PROCESS_QUERY_LIMITED_INFORMATION, 0, int(pid))
        if not handle:
            return None
        try:
            return int(kernel32.GetPriorityClass(ctypes.c_void_p(handle)))
        finally:
            kernel32.CloseHandle(ctypes.c_void_p(handle))
    except Exception as _swallowed:  # noqa: BLE001 — a probe must never raise
        logger.debug("priority-class probe skipped: %s", _swallowed)
        return None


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
    except Exception as _swallowed:  # noqa: BLE001
        logger.debug("child-job adopt skipped: %s", _swallowed)
    return proc


def run(args, **kw: Any):
    _note_spawn(args)
    return subprocess.run(args, **no_window_kwargs(**kw))  # impl-gate: allow-SUBPROCESS-NO-TIMEOUT - the CALLER owns the ceiling; this forwards timeout= verbatim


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
    proc = subprocess.Popen(args, **no_window_kwargs(**kw))
    _note_spawn(args)
    if not detach and kw.get("close_fds", True) is not False:
        adopt(proc)
    return proc


def call(args, **kw: Any):
    _note_spawn(args)
    return subprocess.call(args, **no_window_kwargs(**kw))  # impl-gate: allow-SUBPROCESS-NO-TIMEOUT - the CALLER owns the ceiling; this forwards timeout= verbatim


def check_call(args, **kw: Any):
    _note_spawn(args)
    return subprocess.check_call(args, **no_window_kwargs(**kw))  # impl-gate: allow-SUBPROCESS-NO-TIMEOUT - the CALLER owns the ceiling; this forwards timeout= verbatim


def check_output(args, **kw: Any):
    _note_spawn(args)
    return subprocess.check_output(args, **no_window_kwargs(**kw))  # impl-gate: allow-SUBPROCESS-NO-TIMEOUT - the CALLER owns the ceiling; this forwards timeout= verbatim
