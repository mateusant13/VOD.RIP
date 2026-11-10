"""Mechanism probe A: does a Windows Job Object kill a descendant after the ROOT exits?

Two arms, one variable (the job object):
  CONTROL  no job, root exits first, grandchild holds stdout  -> marker APPEARS
  JOB      same topology, child assigned to a KILL_ON_JOB_CLOSE job -> marker ABSENT

It also records AssignProcessToJobObject's rc, i.e. whether this host allows the
assignment at all (nested-job refusal is the failure mode that would force a
taskkill-only fallback).
"""
import ctypes
import ctypes.wintypes as wt
import json
import os
import subprocess
import sys
import tempfile
import time
from pathlib import Path

JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE = 0x00002000
JobObjectExtendedLimitInformation = 9

k32 = ctypes.WinDLL("kernel32", use_last_error=True)


class IO_COUNTERS(ctypes.Structure):
    _fields_ = [(n, ctypes.c_ulonglong) for n in (
        "ReadOperationCount", "WriteOperationCount", "OtherOperationCount",
        "ReadTransferCount", "WriteTransferCount", "OtherTransferCount")]


class BASIC_LIMIT(ctypes.Structure):
    _fields_ = [
        ("PerProcessUserTimeLimit", ctypes.c_longlong),
        ("PerJobUserTimeLimit", ctypes.c_longlong),
        ("LimitFlags", wt.DWORD),
        ("MinimumWorkingSetSize", ctypes.c_size_t),
        ("MaximumWorkingSetSize", ctypes.c_size_t),
        ("ActiveProcessLimit", wt.DWORD),
        ("Affinity", ctypes.c_size_t),
        ("PriorityClass", wt.DWORD),
        ("SchedulingClass", wt.DWORD),
    ]


class EXTENDED_LIMIT(ctypes.Structure):
    _fields_ = [
        ("BasicLimitInformation", BASIC_LIMIT),
        ("IoInfo", IO_COUNTERS),
        ("ProcessMemoryLimit", ctypes.c_size_t),
        ("JobMemoryLimit", ctypes.c_size_t),
        ("PeakProcessMemoryUsed", ctypes.c_size_t),
        ("PeakJobMemoryUsed", ctypes.c_size_t),
    ]


ROOT = r'''import subprocess, sys
subprocess.Popen([sys.executable, sys.argv[1], sys.argv[2]])
sys.exit(2)
'''

GRAND = r'''import pathlib, sys, time
time.sleep(3.0)
pathlib.Path(sys.argv[1]).write_text("alive\n")
'''


def make_job():
    job = k32.CreateJobObjectW(None, None)
    if not job:
        return None, "CreateJobObject rc=0 err=%d" % ctypes.get_last_error()
    info = EXTENDED_LIMIT()
    info.BasicLimitInformation.LimitFlags = JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
    ok = k32.SetInformationJobObject(
        wt.HANDLE(job), JobObjectExtendedLimitInformation,
        ctypes.byref(info), ctypes.sizeof(info))
    if not ok:
        return None, "SetInformationJobObject rc=0 err=%d" % ctypes.get_last_error()
    return job, ""


def arm(root, grand, work: Path, marker: Path, use_job: bool, hold_s: float):
    job, why = (None, "")
    if use_job:
        job, why = make_job()
        if job is None:
            return {"arm": "JOB", "error": why}
    proc = subprocess.Popen([sys.executable, str(root), str(grand), str(marker)],
                            stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    assigned = None
    if job:
        assigned = bool(k32.AssignProcessToJobObject(
            wt.HANDLE(job), wt.HANDLE(int(proc._handle))))
        if not assigned:
            why = "AssignProcessToJobObject rc=0 err=%d" % ctypes.get_last_error()
    rc = proc.wait(timeout=10)
    if job:
        k32.TerminateJobObject(wt.HANDLE(job), 1)
        deadline = time.monotonic() + 3.0
        while time.monotonic() < deadline:
            try:
                os.close(proc.stdout.fileno())
            except OSError:
                pass
            break
        k32.CloseHandle(wt.HANDLE(job))
    else:
        # the shipped fallback: taskkill on an already-dead root
        subprocess.run(["taskkill", "/F", "/T", "/PID", str(proc.pid)],
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=False)
        try:
            proc.kill()
        except OSError:
            pass
    waited = 0.0
    while waited < hold_s + 2.5 and not marker.exists():
        time.sleep(0.05)
        waited += 0.05
    out = {"arm": "JOB" if use_job else "CONTROL", "root_rc": rc,
           "assigned": assigned, "job_error": why,
           "marker_after_s": round(waited, 2),
           "marker_written": marker.exists()}
    try:
        proc.stdout.close()
    except OSError:
        pass
    try:
        proc.stderr.close()
    except OSError:
        pass
    return out


def main():
    root_dir = Path(tempfile.mkdtemp(prefix="probe-job-"))
    root = root_dir / "root.py"
    grand = root_dir / "grand.py"
    root.write_text(ROOT, encoding="utf-8", newline="\n")
    grand.write_text(GRAND, encoding="utf-8", newline="\n")
    results = []
    for use_job in (False, True):
        marker = root_dir / ("marker-%s.txt" % ("job" if use_job else "control"))
        results.append(arm(root, grand, root_dir, marker, use_job, 3.0))
    print(json.dumps(results, indent=2))
    print("PROBE-A %s" % (
        "PASS: job kills the descendant, control reproduces"
        if (results[0].get("marker_written") is True
            and results[1].get("marker_written") is False
            and results[1].get("assigned") is True)
        else "FAIL"))
    return 0


if __name__ == "__main__":
    sys.exit(main())
