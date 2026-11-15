"""Probe: job membership established BEFORE any oracle user code runs.

Shape under test (to be ported into tools/delta_minimize.py):
  1. create the job object with KILL_ON_JOB_CLOSE
  2. spawn the child CREATE_SUSPENDED
  3. AssignProcessToJobObject on the still-suspended process
  4. resume the primary thread (Toolhelp snapshot -> OpenThread -> ResumeThread)
  5. the child's FIRST user-code action proves membership (IsProcessInJob) and
     spawns a grandchild; TerminateJobObject must kill both.
"""
import ctypes
import ctypes.wintypes as wt
import subprocess
import sys
import tempfile
import time
from pathlib import Path

CREATE_SUSPENDED = 0x00000004
KILL_ON_JOB_CLOSE = 0x00002000
EXTENDED_LIMIT = 9
TH32CS_SNAPTHREAD = 0x00000004
THREAD_SUSPEND_RESUME = 0x0002

k = ctypes.WinDLL("kernel32", use_last_error=True)
k.CreateJobObjectW.restype = wt.HANDLE
k.CreateJobObjectW.argtypes = [ctypes.c_void_p, wt.LPCWSTR]
k.SetInformationJobObject.restype = wt.BOOL
k.SetInformationJobObject.argtypes = [wt.HANDLE, ctypes.c_int, ctypes.c_void_p, wt.DWORD]
k.AssignProcessToJobObject.restype = wt.BOOL
k.AssignProcessToJobObject.argtypes = [wt.HANDLE, wt.HANDLE]
k.TerminateJobObject.restype = wt.BOOL
k.TerminateJobObject.argtypes = [wt.HANDLE, wt.UINT]
k.CloseHandle.restype = wt.BOOL
k.CloseHandle.argtypes = [wt.HANDLE]
k.CreateToolhelp32Snapshot.restype = wt.HANDLE
k.CreateToolhelp32Snapshot.argtypes = [wt.DWORD, wt.DWORD]
k.Thread32First.restype = wt.BOOL
k.Thread32First.argtypes = [wt.HANDLE, ctypes.c_void_p]
k.Thread32Next.restype = wt.BOOL
k.Thread32Next.argtypes = [wt.HANDLE, ctypes.c_void_p]
k.OpenThread.restype = wt.HANDLE
k.OpenThread.argtypes = [wt.DWORD, wt.BOOL, wt.DWORD]
k.ResumeThread.restype = wt.DWORD
k.ResumeThread.argtypes = [wt.HANDLE]
k.GetCurrentProcess.restype = wt.HANDLE
k.GetCurrentProcess.argtypes = []
k.IsProcessInJob.restype = wt.BOOL
k.IsProcessInJob.argtypes = [wt.HANDLE, wt.HANDLE, ctypes.POINTER(wt.BOOL)]


class _Basic(ctypes.Structure):
    _fields_ = [("PerProcessUserTimeLimit", ctypes.c_longlong),
                ("PerJobUserTimeLimit", ctypes.c_longlong),
                ("LimitFlags", wt.DWORD),
                ("MinimumWorkingSetSize", ctypes.c_size_t),
                ("MaximumWorkingSetSize", ctypes.c_size_t),
                ("ActiveProcessLimit", wt.DWORD),
                ("Affinity", ctypes.c_size_t),
                ("PriorityClass", wt.DWORD),
                ("SchedulingClass", wt.DWORD)]


class _Io(ctypes.Structure):
    _fields_ = [(n, ctypes.c_ulonglong) for n in
                ("ReadOperationCount", "WriteOperationCount", "OtherOperationCount",
                 "ReadTransferCount", "WriteTransferCount", "OtherTransferCount")]


class _Ext(ctypes.Structure):
    _fields_ = [("BasicLimitInformation", _Basic), ("IoInfo", _Io),
                ("ProcessMemoryLimit", ctypes.c_size_t),
                ("JobMemoryLimit", ctypes.c_size_t),
                ("PeakProcessMemoryUsed", ctypes.c_size_t),
                ("PeakJobMemoryUsed", ctypes.c_size_t)]


class THREADENTRY32(ctypes.Structure):
    _fields_ = [("dwSize", wt.DWORD), ("cntUsage", wt.DWORD),
                ("th32ThreadID", wt.DWORD), ("th32OwnerProcessID", wt.DWORD),
                ("tpBasePri", ctypes.c_long), ("tpDeltaPri", ctypes.c_long),
                ("dwFlags", wt.DWORD)]


def create_job():
    job = k.CreateJobObjectW(None, None)
    if not job:
        raise OSError("CreateJobObjectW")
    info = _Ext()
    info.BasicLimitInformation.LimitFlags = KILL_ON_JOB_CLOSE
    if not k.SetInformationJobObject(wt.HANDLE(job), EXTENDED_LIMIT,
                                     ctypes.byref(info), ctypes.sizeof(info)):
        k.CloseHandle(wt.HANDLE(job))
        raise OSError("SetInformationJobObject")
    return wt.HANDLE(job)


def primary_thread(pid):
    snap = k.CreateToolhelp32Snapshot(TH32CS_SNAPTHREAD, 0)
    if not snap or snap == wt.HANDLE(-1).value:
        raise OSError("snapshot")
    try:
        entry = THREADENTRY32()
        entry.dwSize = ctypes.sizeof(THREADENTRY32)
        ok = k.Thread32First(snap, ctypes.byref(entry))
        while ok:
            if entry.th32OwnerProcessID == pid:
                return entry.th32ThreadID
            ok = k.Thread32Next(snap, ctypes.byref(entry))
        return None
    finally:
        k.CloseHandle(wt.HANDLE(snap))


CHILD = r'''
import ctypes, ctypes.wintypes as wt, pathlib, subprocess, sys, time
k = ctypes.WinDLL("kernel32")
k.GetCurrentProcess.restype = wt.HANDLE
k.IsProcessInJob.argtypes = [wt.HANDLE, wt.HANDLE, ctypes.POINTER(wt.BOOL)]
injob = wt.BOOL()
k.IsProcessInJob(k.GetCurrentProcess(), None, ctypes.byref(injob))
pathlib.Path(sys.argv[1] + ".jobflag").write_text(str(int(injob.value)))
# FIRST action after the membership probe: spawn a detached grandchild
subprocess.Popen([sys.executable, "-c",
                  "import pathlib,sys,time;time.sleep(3);pathlib.Path(sys.argv[1]).write_text('survived')",
                  sys.argv[2]])
time.sleep(0.2)
sys.exit(1)
'''

root = Path(tempfile.mkdtemp(dir=".", prefix="probe-barrier-"))
flag = root / "jobflag.txt"
marker = root / "marker.txt"
child = root / "oracle.py"
child.write_text(CHILD, encoding="utf-8", newline="\n")

job = create_job()
print("job handle", job.value, "bits", job.value.bit_length())
proc = subprocess.Popen([sys.executable, str(child), str(flag), str(marker)],
                        stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                        stderr=subprocess.PIPE, creationflags=CREATE_SUSPENDED)
time.sleep(0.6)                       # a deliberate delay BEFORE any resume
print("suspended-for-0.6s jobflag_exists=%s marker_exists=%s"
      % (flag.with_suffix(".jobflag").exists() or (root / "jobflag.txt.jobflag").exists(),
         marker.exists()))
tid = primary_thread(proc.pid)
print("primary tid", tid)
ok = k.AssignProcessToJobObject(job, wt.HANDLE(int(proc._handle)))
print("assign", ok)
th = k.OpenThread(THREAD_SUSPEND_RESUME, False, tid)
print("open_thread", th, "resume_prev", k.ResumeThread(wt.HANDLE(th)))
k.CloseHandle(wt.HANDLE(th))
proc.wait(timeout=20)
time.sleep(0.5)
print("jobflag", (root / "jobflag.txt.jobflag").read_text() if (root / "jobflag.txt.jobflag").exists() else "MISSING")
print("terminate_job", k.TerminateJobObject(job, 1))
time.sleep(3.5)
print("marker_after_terminate", marker.exists())
k.CloseHandle(job)
print("PROBE-BARRIER", "PASS" if (marker.exists() is False) else "FAIL")
