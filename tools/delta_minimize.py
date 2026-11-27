#!/usr/bin/env python3
"""delta_minimize.py -- bounded, deterministic delta debugging for VOD.RIP hunts.

The oracle is the reproduction itself: a candidate counts as FAIL only when it
fails the SAME way as the declared failure (exit code, plus an optional output
signature). Everything else that is not a clean PASS is UNKNOWN, and UNKNOWN is
never evidence that the bug is gone.

Exit codes carry a VERDICT, never a cause (see --help):

    0  MINIMIZED   verified 1-minimal failing case + a passing neighbour written
    1  UNKNOWN     timeout / tool error / budget exhausted / signature mismatch /
                   unverifiable 1-minimality -- nothing was claimed
    2  NO-REPRO    the full input does not reproduce the declared failure
    3  USAGE       bad arguments (including a command with no {case} token)

Determinism: element order is preserved, splits are contiguous and stable, no
randomness and no wall-clock value enters the report. The oracle is assumed to
be deterministic for a given candidate; if it is not, minimization is invalid
and the tool cannot detect that for you.

Bound: the number of oracle executions is capped by --max-trials. Every execution
is wall-clock bounded as a process TREE, not only as the direct child, and the
tree is still bounded when the direct child exits first. On Windows the job object
is created BEFORE the oracle exists: the child is spawned suspended, assigned to a
job with KILL_ON_JOB_CLOSE, and only then resumed, so no oracle code -- and no
descendant it spawns -- can run outside the job. That ordering is structural, not
a race won by milliseconds. `taskkill /T` needs a live root and is not used. If the
job cannot be created or assigned, the trial refuses with UNKNOWN
(`tree-guard-unavailable:...`) before any oracle code runs, and a degraded guard
can never produce MINIMIZED. On POSIX the oracle runs in its own session and its
remembered process group is signalled; that branch is present in code but was not
measured on this Windows host. A trial that emits no output before
min(--timeout, --first-output-timeout) is killed as silence. Kill and pipe-drain
cleanup are themselves bounded (CLEANUP_MARGIN_S), so the worst case is
max_trials * (timeout + CLEANUP_MARGIN_S), not max_trials * timeout. Each stream
is stored up to 1 MiB; further bytes are drained but not matched, so a --fail-match
signature beyond that cap reads as a mismatch (UNKNOWN, never FAIL).

Publication: report.json is authoritative. It is atomically replaced at the start
of every run with verdict INCOMPLETE and again with the final verdict, so a
failed or crashed rerun cannot leave an older MINIMIZED report looking current.
minimal.txt and neighbor.txt are installed as ONE pair: each target's previous
bytes are read first, and if either replace fails -- or the written bytes do not
verify -- every changed target is restored before the error is reported, so the
previous verified pair stays byte-identical. Two files cannot be replaced by one
atomic syscall, so the commit point is the report: a consumer must accept the pair
only from a MINIMIZED report, whose minimal_sha256/neighbor_sha256 bind it, and a
run that fails between the two replaces leaves report.json at INCOMPLETE. A
failed run's own report has artifacts={} and no result claims (retained, removed
and elements_out are null whenever the verdict is not MINIMIZED). Each run that
reaches the reducer is archived under runs/<run_id>/ before the top-level pair
changes; if the pair cannot be installed, the archived report is corrected to the
same UNKNOWN verdict instead of being left with a MINIMIZED claim. An input-read
or encoding failure is reported in the top-level report but has no archive. One
output directory has ONE writer: an OS advisory lock is taken before anything is
published, so a second concurrent invocation refuses with UNKNOWN and
output-dir-in-use instead of racing the first one's report and archive. The lock
is released by the kernel when a writer dies, so a crash cannot strand it. A
pre-existing symlink or hardlink at a managed output path is refused, never
followed.


Usage (the oracle command is a JSON argv array; "{case}" is the candidate file):

    python tools/delta_minimize.py \
        --input case.txt --out-dir out \
        --cmd '["py","-3","repro.py","{case}"]' \
        --timeout 20 --max-trials 200

Output: report.json in --out-dir; minimal.txt and neighbor.txt only on 0, plus an
archived runs/<run_id>/ copy of every completed run's report.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path

# Every child process (the oracle, the CLI selftests) goes through the one hidden
# launcher: a console program started from a host with no console shows a window
# on the owner's desktop. See scripts/lib/hidden_exec.py.
def _hidden_lib() -> Path:
    """`scripts/lib` of the repo that hosts this tool.

    Resolved from ``__file__`` first, then from the cwd's ancestors: the mutation
    harness in ``tests/test_delta_minimize.py`` copies this file OUT of the tree,
    and a resolver that only knows ``parents[1]`` makes every copy die on
    ``import hidden_exec`` before it can be measured - measured 2026-11-27, four
    arms of that file were red for this reason alone.
    """
    tried = []
    for base in (*Path(__file__).resolve().parents, Path.cwd().resolve(), *Path.cwd().resolve().parents):
        cand = base / "scripts" / "lib"
        if (cand / "hidden_exec.py").is_file():
            return cand
        tried.append(str(cand))
    raise RuntimeError("delta_minimize: scripts/lib/hidden_exec.py not found from " + " | ".join(tried[:4]))


sys.path.insert(0, str(_hidden_lib()))
from hidden_exec import no_window_kwargs  # noqa: E402
from hidden_exec import run as hidden_run  # noqa: E402

PASS = "PASS"
FAIL = "FAIL"
UNKNOWN = "UNKNOWN"

MINIMIZED = "MINIMIZED"
NO_REPRO = "NO-REPRO"
USAGE = "USAGE"

INCOMPLETE = "INCOMPLETE"  # report-only state; never an exit code

EXIT_CODES = {MINIMIZED: 0, UNKNOWN: 1, NO_REPRO: 2, USAGE: 3}
VERSION = "1.0.0"
TOOL = "delta_minimize"

FIRST_OUTPUT_CEILING_S = 10.0   # default progress ceiling, capped by --timeout
DRAIN_TIMEOUT_S = 1.0           # after the root exits, how long inherited stdout may hold us
KILL_WAIT_S = 2.0               # bounded wait for a killed tree
READER_JOIN_S = 1.0             # bounded wait per output reader after the tree is killed
OUTPUT_CAP = 1 << 20            # per stream; extra bytes are drained but not stored
LOCK_NAME = ".delta-minimize.lock"  # single-writer latch for one output directory

# Per-trial wall-clock allowance BEYOND --timeout, named so the docstring's bound
# is arithmetic rather than a promise: drain + root wait + two reader joins.
CLEANUP_MARGIN_S = DRAIN_TIMEOUT_S + KILL_WAIT_S + 2 * READER_JOIN_S



# --------------------------------------------------------------------------- #
# candidate I/O -- lossless round-trip of one element per line
# --------------------------------------------------------------------------- #

def load_elements_text(text: str) -> list:
    """Read a candidate as lines. A trailing newline is normalised, not lost."""
    if text == "":
        return []
    lines = text.split("\n")
    if lines and lines[-1] == "":
        lines.pop()
    return lines


def load_elements(path: Path) -> list:
    return load_elements_text(path.read_text(encoding="utf-8"))


def render(elements) -> str:
    """Serialise elements to the exact bytes the oracle will see."""
    if not elements:
        return ""
    return "\n".join(elements) + "\n"


def sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def sha256_file_bytes(raw: bytes) -> str:
    """Digest of the raw input file, before line normalisation."""
    return hashlib.sha256(raw).hexdigest()


def multiset_delta(elements, kept) -> list:
    """Elements removed from `elements` to obtain `kept`, as a multiset.

    Value membership (`e not in kept`) deletes every copy of a duplicated
    element from the report, so the report's own arithmetic stops matching the
    actual reduction. Consume one matching copy per element instead.
    """
    remaining = list(kept)
    removed = []
    for element in elements:
        if element in remaining:
            remaining.remove(element)
        else:
            removed.append(element)
    return removed


# --------------------------------------------------------------------------- #
# oracle
# --------------------------------------------------------------------------- #

class BudgetExhausted(RuntimeError):
    """The declared trial budget is spent. Not a PASS, not a FAIL."""


@dataclass
class Trial:
    status: str
    rc: "int | None" = None
    reason: str = ""
    stdout: str = ""
    stderr: str = ""


class UnsafeOutputPath(OSError):
    """A managed output path is a symlink/hardlink or otherwise unsafe."""


class OutputDirBusy(OSError):
    """Another invocation is already publishing into this output directory."""


def _win_job_module():
    """Bind kernel32's job-object calls lazily; None when unavailable.

    A job object is the only Windows mechanism that kills a process TREE by
    handle: `taskkill /T /PID <root>` needs a live root, so it is a no-op once
    the direct child has exited and left a descendant holding the pipes.
    """
    try:
        import ctypes
        import ctypes.wintypes as wt

        class _IoCounters(ctypes.Structure):
            _fields_ = [(name, ctypes.c_ulonglong) for name in (
                "ReadOperationCount", "WriteOperationCount", "OtherOperationCount",
                "ReadTransferCount", "WriteTransferCount", "OtherTransferCount")]

        class _BasicLimit(ctypes.Structure):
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

        class _ExtendedLimit(ctypes.Structure):
            _fields_ = [
                ("BasicLimitInformation", _BasicLimit),
                ("IoInfo", _IoCounters),
                ("ProcessMemoryLimit", ctypes.c_size_t),
                ("JobMemoryLimit", ctypes.c_size_t),
                ("PeakProcessMemoryUsed", ctypes.c_size_t),
                ("PeakJobMemoryUsed", ctypes.c_size_t),
            ]

        class _ThreadEntry(ctypes.Structure):
            # THREADENTRY32; LONG is 32-bit on Windows, so c_long is correct.
            _fields_ = [
                ("dwSize", wt.DWORD),
                ("cntUsage", wt.DWORD),
                ("th32ThreadID", wt.DWORD),
                ("th32OwnerProcessID", wt.DWORD),
                ("tpBasePri", ctypes.c_long),
                ("tpDeltaPri", ctypes.c_long),
                ("dwFlags", wt.DWORD),
            ]

        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        # Pointer-width declarations matter: ctypes' default restype is c_int, so
        # an undeclared call truncates (and sign-extends) a 64-bit HANDLE. A handle
        # whose bit 31 is set would then be silently unusable -- the job would
        # exist but never own the child, which is the degraded mode this file
        # refuses to publish under.
        kernel32.CreateJobObjectW.restype = wt.HANDLE
        kernel32.CreateJobObjectW.argtypes = [ctypes.c_void_p, wt.LPCWSTR]
        kernel32.SetInformationJobObject.restype = wt.BOOL
        kernel32.SetInformationJobObject.argtypes = [
            wt.HANDLE, ctypes.c_int, ctypes.c_void_p, wt.DWORD]
        kernel32.AssignProcessToJobObject.restype = wt.BOOL
        kernel32.AssignProcessToJobObject.argtypes = [wt.HANDLE, wt.HANDLE]
        kernel32.TerminateJobObject.restype = wt.BOOL
        kernel32.TerminateJobObject.argtypes = [wt.HANDLE, wt.UINT]
        kernel32.CloseHandle.restype = wt.BOOL
        kernel32.CloseHandle.argtypes = [wt.HANDLE]
        kernel32.CreateToolhelp32Snapshot.restype = wt.HANDLE
        kernel32.CreateToolhelp32Snapshot.argtypes = [wt.DWORD, wt.DWORD]
        kernel32.Thread32First.restype = wt.BOOL
        kernel32.Thread32First.argtypes = [wt.HANDLE, ctypes.c_void_p]
        kernel32.Thread32Next.restype = wt.BOOL
        kernel32.Thread32Next.argtypes = [wt.HANDLE, ctypes.c_void_p]
        kernel32.OpenThread.restype = wt.HANDLE
        kernel32.OpenThread.argtypes = [wt.DWORD, wt.BOOL, wt.DWORD]
        kernel32.ResumeThread.restype = wt.DWORD
        kernel32.ResumeThread.argtypes = [wt.HANDLE]

        return {
            "ctypes": ctypes,
            "wt": wt,
            "kernel32": kernel32,
            "ExtendedLimit": _ExtendedLimit,
            "ThreadEntry": _ThreadEntry,
        }
    except (ImportError, OSError, AttributeError):
        return None


_WIN_JOB = None          # cached binding, or False when the host cannot offer one
_WIN_JOB_PROBED = False


def _win_job():
    global _WIN_JOB, _WIN_JOB_PROBED
    if not _WIN_JOB_PROBED:
        _WIN_JOB = _win_job_module() if os.name == "nt" else False
        _WIN_JOB_PROBED = True
    return _WIN_JOB or None


class TreeGuardUnavailable(RuntimeError):
    """No mechanism that bounds the whole tree could be established.

    This is a refusal, not a degradation: the trial must not run, or must not be
    published, because nothing would bound its descendants.
    """


# Spawn flags / Toolhelp constants, named so the barrier is readable.
_SPAWN_SUSPENDED = 0x00000004          # CREATE_SUSPENDED

_TH32CS_SNAPTHREAD = 0x00000004
_THREAD_SUSPEND_RESUME = 0x0002


def _robust_guard_modes():
    """The mechanisms whose tree bound this build is willing to publish under."""
    return ("job-object",) if os.name == "nt" else ("process-group",)


class _ProcessTreeGuard:
    """Owns the oracle's whole process tree, not just the direct child.

    Windows: a job object with JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE, created BEFORE
    the child exists and populated while the child is still suspended, so the
    child's very first instruction already runs inside the job. Terminating the
    job, or closing its last handle, kills every assigned descendant -- including
    after the root has exited, which is exactly the shape `taskkill /T` cannot
    reach (it needs a live root). POSIX: the oracle's own session/process group,
    remembered while the root is alive so the group can still be signalled once it
    is not.

    There is deliberately NO weaker fallback. If the job cannot be created or the
    suspended child cannot be assigned, `prepare`/`bind` raise
    `TreeGuardUnavailable` and the trial is UNKNOWN before any oracle code runs.
    """

    JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE = 0x00002000
    JOB_OBJECT_EXTENDED_LIMIT_INFORMATION = 9

    def __init__(self):
        self.mode = "none"
        self._job = None      # job handle (int) while a job owns the tree
        self._pid = None
        self._pgid = None

    # -- setup ----------------------------------------------------------- #

    def prepare(self) -> dict:
        """Establish the mechanism BEFORE the oracle exists; return Popen kwargs."""
        if os.name == "nt":
            job = self._create_job()
            if job is None:
                raise TreeGuardUnavailable("tree-guard-unavailable:job-object")
            self._job = job
            self.mode = "job-object"
            # CREATE_SUSPENDED (so the job object owns it before it runs a single
            # instruction); the hidden flags are added AT THE POPEN CALL
            # (**no_window_kwargs), so the proof sits on the spawn itself and cannot
            # drift away from it.
            return {"creationflags": _SPAWN_SUSPENDED}
        # A dedicated process group is what the guard signals on POSIX.
        return {"start_new_session": True}

    def bind(self, proc) -> str:
        """Assign the still-suspended child, then resume it. Returns the mode.

        The child has executed nothing at this point: CREATE_SUSPENDED keeps the
        primary thread suspended, so the assignment cannot be raced by any
        descendant the oracle would spawn.
        """
        if os.name == "nt":
            if not self._assign(self._job, proc):
                raise TreeGuardUnavailable("tree-guard-unavailable:assign-failed")
            if not self._resume(proc):
                raise TreeGuardUnavailable("tree-guard-unavailable:resume-failed")
            return self.mode
        self._pid = proc.pid
        try:
            self._pgid = os.getpgid(proc.pid)   # captured BEFORE the root can exit
        except OSError:
            raise TreeGuardUnavailable(
                "tree-guard-unavailable:process-group") from None
        self.mode = "process-group"
        return self.mode

    def _create_job(self):
        api = _win_job()
        if api is None:
            return None
        try:
            ctypes = api["ctypes"]
            kernel32 = api["kernel32"]
            handle = kernel32.CreateJobObjectW(None, None)   # HANDLE restype
            if not handle:
                return None
            info = api["ExtendedLimit"]()
            info.BasicLimitInformation.LimitFlags = self.JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
            if not kernel32.SetInformationJobObject(
                    handle,
                    self.JOB_OBJECT_EXTENDED_LIMIT_INFORMATION,
                    ctypes.byref(info), ctypes.sizeof(info)):
                kernel32.CloseHandle(handle)
                return None
            return handle
        except (OSError, AttributeError, TypeError, ValueError):
            return None

    @staticmethod
    def _assign(job, proc) -> bool:
        api = _win_job()
        if api is None or job is None:
            return False
        try:
            return bool(api["kernel32"].AssignProcessToJobObject(
                api["wt"].HANDLE(job),
                api["wt"].HANDLE(int(proc._handle))))
        except (OSError, AttributeError, TypeError, ValueError):
            return False

    @staticmethod
    def _resume(proc) -> bool:
        """Resume the primary thread; False unless it was suspended exactly once."""
        api = _win_job()
        if api is None:
            return False
        kernel32, wt = api["kernel32"], api["wt"]
        try:
            tid = _primary_thread_id(api, proc.pid)
            if not tid:
                return False
            thread = kernel32.OpenThread(_THREAD_SUSPEND_RESUME, False, tid)
            if not thread:
                return False
            try:
                previous = kernel32.ResumeThread(thread)
            finally:
                kernel32.CloseHandle(thread)
            # CREATE_SUSPENDED leaves the count at exactly 1. Anything else means
            # the child was NOT suspended when it was assigned, so the barrier was
            # not established and the run must refuse rather than guess.
            return previous == 1
        except (OSError, AttributeError, TypeError, ValueError):
            return False

    # -- teardown -------------------------------------------------------- #

    def terminate(self) -> str:
        """Kill every descendant. '' means the mechanism reported success."""
        if self._job is not None:
            api = _win_job()
            if api is None:
                return "job-terminate-failed"
            try:
                if api["kernel32"].TerminateJobObject(
                        api["wt"].HANDLE(self._job), 1):
                    return ""
                return "job-terminate-failed"
            except (OSError, AttributeError, TypeError, ValueError):
                return "job-terminate-failed"
        if self._pgid is not None:
            try:
                os.killpg(self._pgid, signal.SIGKILL)
                return ""
            except ProcessLookupError:
                return ""            # every member is already gone
            except OSError:
                return "killpg-failed"
        return "no-tree-guard"

    def close(self) -> None:
        """Release the guard. Closing the job handle kills anything left in it."""
        if self._job is not None:
            api = _win_job()
            if api is not None:
                try:
                    api["kernel32"].CloseHandle(api["wt"].HANDLE(self._job))
                except (OSError, AttributeError, TypeError, ValueError):
                    pass
            self._job = None


def _primary_thread_id(api, pid):
    """The (single) thread of a suspended process, via the documented Toolhelp API."""
    kernel32, wt, ctypes = api["kernel32"], api["wt"], api["ctypes"]
    invalid = wt.HANDLE(-1).value
    snapshot = kernel32.CreateToolhelp32Snapshot(_TH32CS_SNAPTHREAD, 0)
    if not snapshot or int(snapshot) == invalid:
        return None
    try:
        entry = api["ThreadEntry"]()
        entry.dwSize = ctypes.sizeof(api["ThreadEntry"])
        found = None
        ok = kernel32.Thread32First(snapshot, ctypes.byref(entry))
        while ok:
            if entry.th32OwnerProcessID == pid:
                found = entry.th32ThreadID
                break
            ok = kernel32.Thread32Next(snapshot, ctypes.byref(entry))
        return found
    finally:
        kernel32.CloseHandle(snapshot)


def _join_readers(readers) -> list:
    """Join output readers within READER_JOIN_S each; return the ones still alive.

    A reader blocked in `read()` must never be closed out from under: `close()`
    waits for that read, which is how a stdout-holding descendant used to turn a
    1 s timeout into an 8 s return. Abandoning a still-blocked reader leaks one
    file descriptor; closing it would risk a descriptor-reuse race.
    """
    deadline = time.monotonic() + READER_JOIN_S
    for reader in readers:
        reader.join(max(0.0, deadline - time.monotonic()))
    return [reader for reader in readers if reader.is_alive()]


def _close_readers(pipes, readers) -> None:
    """Close a pipe only when its own reader has stopped."""
    for pipe, reader in zip(pipes, readers):
        if reader.is_alive():
            continue
        try:
            pipe.close()
        except OSError:
            pass


def _discard_process(proc) -> None:
    """Kill a child that was never allowed to run, boundedly.

    Used when the guard could not be established: on Windows the child is still
    suspended, so this is the only action it will ever see.
    """
    for pipe in (getattr(proc, "stdout", None), getattr(proc, "stderr", None)):
        try:
            if pipe is not None:
                pipe.close()
        except (OSError, ValueError):
            pass
    try:
        proc.kill()
    except (OSError, ValueError):
        pass
    try:
        proc.wait(timeout=KILL_WAIT_S)
    except (subprocess.TimeoutExpired, OSError):
        pass



def _run_bounded(argv, timeout: float, first_output_timeout: float, workdir):
    """Run one oracle trial with bounded output and a tree kill on every bound.

    Returns (rc, stdout, stderr, reason, guard_mode). A non-empty reason is an
    UNKNOWN verdict: timeout, first-output silence, a drain that a descendant
    still holds open after the root exited, or a tree that could not be torn down.
    The tree is terminated on EVERY path, including the healthy one, because a
    descendant that closed stdio is invisible to the readers and would otherwise
    outlive the verdict.
    """
    first_output_timeout = min(float(timeout), float(first_output_timeout))
    guard = _ProcessTreeGuard()
    try:
        popen_kwargs = guard.prepare()
    except TreeGuardUnavailable as exc:
        # Nothing was spawned: an unguarded tree is never run, so no oracle code
        # has executed and no descendant can exist.
        return None, "", "", str(exc), guard.mode
    try:
        proc = subprocess.Popen(
            argv, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
            stderr=subprocess.PIPE, cwd=workdir, **no_window_kwargs(popen_kwargs),
        )
    except OSError as exc:
        guard.close()
        return None, "", "", "spawn-error:%s" % type(exc).__name__, guard.mode

    try:
        guard_mode = guard.bind(proc)
    except TreeGuardUnavailable as exc:
        # The child is still suspended here, so it has executed nothing; kill it
        # rather than let an unguarded oracle run.
        _discard_process(proc)
        guard.close()
        return None, "", "", str(exc), guard.mode

    out_buf, err_buf = bytearray(), bytearray()
    lock = threading.Lock()

    def pump(pipe, buf):
        try:
            # fail-fast-ok: the pipe pump ends at EOF when the child's stdout closes
            while True:
                chunk = pipe.read(4096)
                if not chunk:
                    break
                with lock:
                    room = OUTPUT_CAP - len(buf)
                    if room > 0:
                        buf.extend(chunk[:room])
        except (OSError, ValueError):
            pass
        finally:
            try:
                pipe.close()
            except OSError:
                pass

    readers = [
        threading.Thread(target=pump, args=(proc.stdout, out_buf), daemon=True),
        threading.Thread(target=pump, args=(proc.stderr, err_buf), daemon=True),
    ]
    for reader in readers:
        reader.start()

    start = time.monotonic()
    overall_deadline = start + float(timeout)
    silence_deadline = start + first_output_timeout
    reason = ""
    while True:
        rc = proc.poll()
        if rc is not None:
            break
        now = time.monotonic()
        if now >= overall_deadline:
            reason = "timeout"
            break
        with lock:
            saw_output = bool(out_buf or err_buf)
        if not saw_output and now >= silence_deadline:
            reason = "first-output-timeout"
            break
        time.sleep(0.01)

    if reason:
        guard.terminate()
        try:
            proc.wait(timeout=KILL_WAIT_S)
        except subprocess.TimeoutExpired:
            pass
        _join_readers(readers)
        _close_readers((proc.stdout, proc.stderr), readers)
        guard.close()
        return proc.returncode, "", "", reason, guard_mode

    # The root exited. Bound the drain -- a grandchild can still own the pipe --
    # and then tear the tree down regardless: a descendant that closed stdio is
    # not visible here at all.
    drain_deadline = time.monotonic() + DRAIN_TIMEOUT_S
    while (time.monotonic() < drain_deadline
           and any(reader.is_alive() for reader in readers)):
        # 50 ms, not 10: a drain poll at 100 Hz is a spin on a box that is
        # already busy, and the deadline above is the real bound
        # (perf_offenders HOT-SLEEP floor, 2026-11-08).
        time.sleep(0.05)
    stalled = any(reader.is_alive() for reader in readers)

    with lock:
        out = bytes(out_buf).decode("utf-8", errors="replace")
        err = bytes(err_buf).decode("utf-8", errors="replace")

    problem = guard.terminate()
    try:
        proc.wait(timeout=KILL_WAIT_S)
    except subprocess.TimeoutExpired:
        pass
    _join_readers(readers)
    _close_readers((proc.stdout, proc.stderr), readers)
    guard.close()

    if stalled:
        return rc, "", "", "output-drain-timeout", guard_mode
    if problem:
        return rc, "", "", "tree-kill-incomplete:%s" % problem, guard_mode
    return rc, out, err, "", guard_mode


def _assert_safe_outputs(out_dir: Path) -> None:
    """Refuse managed paths that are links; never follow or overwrite a target."""
    if os.path.islink(out_dir):
        raise UnsafeOutputPath("out-dir-is-a-symlink")
    for name in ("candidate.txt", "minimal.txt", "neighbor.txt", "report.json",
                 LOCK_NAME):
        path = out_dir / name
        if not os.path.lexists(path):
            continue
        info = os.lstat(path)
        if stat.S_ISLNK(info.st_mode):
            raise UnsafeOutputPath("symlink:%s" % name)
        if stat.S_ISREG(info.st_mode) and info.st_nlink > 1:
            raise UnsafeOutputPath("hardlink:%s" % name)
    runs = out_dir / "runs"
    if os.path.lexists(runs) and (os.path.islink(runs) or not runs.is_dir()):
        raise UnsafeOutputPath("runs-is-not-a-directory")


def _acquire_output_lock(out_dir: Path) -> int:
    """One writer per output directory, or a deterministic refusal.

    An OS advisory lock rather than a pid file: the kernel drops it when the
    holder dies, so a crash cannot strand a directory, and the refusal is
    immediate instead of queueing behind another writer.
    """
    path = out_dir / LOCK_NAME
    fd = os.open(path, os.O_RDWR | os.O_CREAT, 0o600)
    try:
        if os.fstat(fd).st_size == 0:
            os.write(fd, b"0")          # one byte to hold the advisory lock
        # Always lock the SAME byte, or two processes could hold different ones.
        os.lseek(fd, 0, os.SEEK_SET)
        if os.name == "nt":
            import msvcrt
            msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError as exc:
        try:
            os.close(fd)
        except OSError:
            pass
        raise OutputDirBusy("output-dir-in-use:%s" % out_dir) from exc
    return fd


def _release_output_lock(fd) -> None:
    """Drop the latch. The fd owns it; the file is left in place deliberately."""
    try:
        if os.name == "nt":
            import msvcrt
            os.lseek(fd, 0, os.SEEK_SET)
            msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
        else:
            import fcntl
            fcntl.flock(fd, fcntl.LOCK_UN)
    except OSError:
        pass
    try:
        os.close(fd)
    except OSError:
        pass



class PairPublishError(OSError):
    """The top-level pair could not be installed; every target was restored."""


class PairRestoreError(PairPublishError):
    """The pair could not be installed AND a prior target could not be restored."""


def _atomic_write_bytes(path: Path, raw: bytes) -> None:
    """Write beside the target and replace atomically; never write through a link."""
    path = Path(path)
    fd, tmp_name = tempfile.mkstemp(prefix=".tmp-", dir=str(path.parent))
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(raw)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_name, path)
    finally:
        if os.path.exists(tmp_name):
            try:
                os.unlink(tmp_name)
            except OSError:
                pass


def _atomic_write_text(path: Path, text: str) -> None:
    _atomic_write_bytes(path, text.encode("utf-8"))


def _restore_pair(targets, prior) -> None:
    """Put each changed target back to its exact previous bytes.

    A target that is already byte-identical is left alone: rewriting it would
    turn an unrelated read-only neighbour into a second failure and lose the
    information about which file the fault actually hit.
    """
    failed = []
    for path in targets:
        before = prior[path]
        try:
            current = path.read_bytes()
        except OSError:
            current = None
        if current == before:
            continue
        try:
            if before is None:
                path.unlink()
            else:
                _atomic_write_bytes(path, before)
        except OSError:
            failed.append(path.name)
    if failed:
        raise PairRestoreError(
            "pair-restore-failed:%s" % ",".join(sorted(failed)))


PAIR_NAMES = ("minimal.txt", "neighbor.txt")


def _install_pair(out_dir: Path, minimal_text: str, neighbor_text: str) -> dict:
    """Install both pair files, or leave the previous verified pair byte-identical.

    Two files cannot be replaced by one atomic syscall, so the second replace can
    fail after the first has landed. That is the measured defect this function
    exists for: the previous `minimal.txt` was already overwritten when
    `neighbor.txt` failed, leaving a split pair under an UNKNOWN report. Here the
    previous bytes are read first, the write is verified, and every changed
    target is restored before the error escapes. The previous bytes are returned
    so the caller can extend the same rollback over the report commit.
    """
    targets = [out_dir / name for name in PAIR_NAMES]
    texts = [minimal_text, neighbor_text]
    prior = {}
    for path in targets:
        try:
            prior[path] = path.read_bytes()
        except FileNotFoundError:
            prior[path] = None
        except OSError as exc:
            # Without the previous bytes there is no way to promise a restore, so
            # nothing is written at all.
            raise PairPublishError(
                "pair-prior-unreadable:%s" % path.name) from exc
    try:
        for path, text in zip(targets, texts):
            raw = text.encode("utf-8")
            _atomic_write_bytes(path, raw)
            if path.read_bytes() != raw:
                raise PairPublishError("pair-verify-failed:%s" % path.name)
    except OSError:
        _restore_pair(targets, prior)
        raise
    return prior


class Oracle:
    """Runs the reproduction against one candidate, bounded and classified.

    Status is decided in this order, and the order is the contract:
      1. timeout            -> UNKNOWN (silence is not a result about the bug)
      2. cannot spawn       -> UNKNOWN (a broken tool cannot clear the case)
      3. no trusted guard   -> UNKNOWN (a tree that was not bounded cannot
                               certify a 1-minimal result, so it is never FAIL)
      4. rc == 0            -> PASS
      5. rc == fail_rc      -> FAIL, but only if --fail-match (when given) is
                               present; otherwise UNKNOWN (a different failure
                               is a second bug, not the one being minimised)
      6. any other rc       -> UNKNOWN
    """

    def __init__(self, template, candidate: Path, *, fail_rc: int = 1,
                 fail_match=None, timeout: float = 30.0, max_trials: int = 200,
                 first_output_timeout: float = FIRST_OUTPUT_CEILING_S,
                 workdir=None, capture: bool = False):
        if int(fail_rc) <= 0:
            raise ValueError("--fail-rc must be > 0")
        if not math.isfinite(float(timeout)) or float(timeout) <= 0:
            raise ValueError("--timeout must be finite and > 0")
        if (not math.isfinite(float(first_output_timeout))
                or float(first_output_timeout) <= 0):
            raise ValueError("--first-output-timeout must be finite and > 0")
        self.template = list(template)
        self.candidate = Path(candidate)
        self.fail_rc = int(fail_rc)
        self.fail_match = fail_match or None
        self.timeout = float(timeout)
        self.max_trials = int(max_trials)
        self.first_output_timeout = float(first_output_timeout)
        self.workdir = workdir
        self.capture = bool(capture)
        self.executions = 0
        self.memo_hits = 0
        self.log = []
        self.tree_guard = "unset"   # mechanism that bounded the last real trial
        self._memo = {}

    def _argv(self) -> list:
        return [tok.replace("{case}", str(self.candidate)) for tok in self.template]

    def run(self, elements, *, force: bool = False) -> Trial:
        key = tuple(elements)
        if not force and key in self._memo:
            self.memo_hits += 1
            return self._memo[key]

        if self.executions >= self.max_trials:
            raise BudgetExhausted("max-trials=%d spent" % self.max_trials)

        self.candidate.write_text(render(elements), encoding="utf-8", newline="\n")
        argv = self._argv()
        self.executions += 1

        rc, out, err, reason, guard_mode = _run_bounded(
            argv, self.timeout, self.first_output_timeout, self.workdir)
        self.tree_guard = guard_mode
        if reason:
            trial = Trial(UNKNOWN, rc, reason)
        elif guard_mode not in _robust_guard_modes():
            # Belt and braces: a trial that ran outside a mechanism this build
            # trusts is never a FAIL, so it can never contribute to MINIMIZED.
            trial = Trial(UNKNOWN, rc, "tree-guard-degraded:%s" % guard_mode)
        elif rc == 0:
            trial = Trial(PASS, rc, "")
        elif rc == self.fail_rc:
            if self.fail_match and self.fail_match not in (out + err):
                trial = Trial(UNKNOWN, rc, "signature-mismatch")
            else:
                trial = Trial(FAIL, rc, "")
        else:
            trial = Trial(UNKNOWN, rc, "unexpected-rc:%d" % rc)
        if self.capture and trial.status != PASS:
            trial.stdout = out[-400:]
            trial.stderr = err[-400:]

        entry = {"n": self.executions, "size": len(elements), "verdict": trial.status}
        if trial.rc is not None:
            entry["rc"] = trial.rc
        if trial.reason:
            entry["reason"] = trial.reason
        self.log.append(entry)

        self._memo[key] = trial
        return trial


# --------------------------------------------------------------------------- #
# ddmin
# --------------------------------------------------------------------------- #

def _ranges(size: int, n: int):
    """Split 0..size into n contiguous, deterministic ranges."""
    n = max(1, min(int(n), size))
    base, extra = divmod(size, n)
    out, start = [], 0
    for i in range(n):
        end = start + base + (1 if i < extra else 0)
        out.append((start, end))
        start = end
    return out


@dataclass
class Result:
    verdict: str
    reason: str
    elements_in: int
    minimal: "list | None" = None
    neighbor: "list | None" = None
    trials: int = 0
    memo_hits: int = 0
    unknown_reasons: "list" = field(default_factory=list)
    trial_log: "list" = field(default_factory=list)


def _one_minimal(cur, oracle: Oracle):
    """Certify 1-minimality and capture the first passing single removal.

    Restarts the pass whenever a removal still fails, so the neighbour is
    always relative to the final set. Returns (cur, neighbor, reason).
    """
    neighbor = None
    unknown = []
    attempts = 0
    while True:
        attempts += 1
        if attempts > 100_000:
            return cur, None, "attempts-exhausted"
        confirm = oracle.run(cur, force=True)
        if confirm.status != FAIL:
            return cur, None, "final-confirm:%s%s" % (
                confirm.status, (":" + confirm.reason) if confirm.reason else "")

        neighbor = None
        shrunk = False
        for i in range(len(cur)):
            cand = cur[:i] + cur[i + 1:]
            trial = oracle.run(cand)
            if trial.status == FAIL:
                cur = cand
                shrunk = True
                break
            if trial.status == PASS:
                if neighbor is None:
                    neighbor = list(cand)
            else:
                unknown.append(trial.reason or trial.status)

        if shrunk:
            continue
        if unknown:
            return cur, None, "unverified-removal:%s" % unknown[0]
        if neighbor is None:
            return cur, None, "no-passing-neighbour"
        return cur, neighbor, "ok"


def minimize(elements, oracle: Oracle) -> Result:
    """Delta-debug `elements` down to a 1-minimal failing set plus a neighbour."""
    unknown_reasons = []

    first = oracle.run(elements)
    if first.status == PASS:
        return Result(NO_REPRO, "full-input-passes", len(elements),
                      trials=oracle.executions, memo_hits=oracle.memo_hits,
                      trial_log=oracle.log)
    if first.status != FAIL:
        return Result(UNKNOWN, "first-trial:%s" % (first.reason or first.status),
                      len(elements), trials=oracle.executions,
                      memo_hits=oracle.memo_hits, trial_log=oracle.log)

    cur = list(elements)
    n = 2
    try:
        while len(cur) >= 2:
            ranges = _ranges(len(cur), n)
            reduced = False

            # (a) keep one chunk -- the smallest case that still fails
            for start, end in ranges:
                trial = oracle.run(cur[start:end])
                if trial.status == FAIL:
                    cur = cur[start:end]
                    n = 2
                    reduced = True
                    break
                if trial.status == UNKNOWN:
                    unknown_reasons.append(trial.reason or trial.status)

            if reduced:
                continue

            # (b) drop one chunk -- the complement
            for start, end in ranges:
                trial = oracle.run(cur[:start] + cur[end:])
                if trial.status == FAIL:
                    cur = cur[:start] + cur[end:]
                    n = max(2, n - 1)
                    reduced = True
                    break
                if trial.status == UNKNOWN:
                    unknown_reasons.append(trial.reason or trial.status)

            if reduced:
                continue
            if n >= len(cur):
                break
            n = min(len(cur), n * 2)

        final, neighbor, reason = _one_minimal(cur, oracle)
    except BudgetExhausted:
        return Result(UNKNOWN, "budget-exhausted:max-trials=%d" % oracle.max_trials,
                      len(elements), trials=oracle.executions,
                      memo_hits=oracle.memo_hits,
                      unknown_reasons=unknown_reasons, trial_log=oracle.log)

    if reason != "ok":
        return Result(UNKNOWN, reason, len(elements), minimal=None,
                      trials=oracle.executions, memo_hits=oracle.memo_hits,
                      unknown_reasons=unknown_reasons, trial_log=oracle.log)

    return Result(MINIMIZED, "ok", len(elements), minimal=final,
                  neighbor=neighbor, trials=oracle.executions,
                  memo_hits=oracle.memo_hits,
                  unknown_reasons=unknown_reasons, trial_log=oracle.log)


# --------------------------------------------------------------------------- #
# report / CLI
# --------------------------------------------------------------------------- #

def _parse_cmd(raw: "str | None", cmd_file: "str | None") -> list:
    text = None
    if cmd_file:
        text = Path(cmd_file).read_text(encoding="utf-8")
    elif raw is not None:
        text = raw
    if text is None:
        raise ValueError("--cmd or --cmd-file is required")
    try:
        argv = json.loads(text)
    except json.JSONDecodeError as exc:
        raise ValueError("--cmd must be a JSON argv array (got %s)" % exc.msg)
    if not isinstance(argv, list) or not argv or not all(isinstance(x, str) for x in argv):
        raise ValueError("--cmd must be a non-empty JSON array of strings")
    if not any("{case}" in tok for tok in argv):
        raise ValueError("--cmd must contain the {case} placeholder")
    return argv


def _report_skeleton(template, *, fail_rc, fail_match, timeout, max_trials,
                     first_output_timeout) -> dict:
    return {
        "tool": TOOL,
        "version": VERSION,
        "verdict": INCOMPLETE,
        "reason": "run-started",
        "run_id": None,
        "input_sha256": None,
        "input_sha256_source": "raw-file-bytes",
        "elements_in": None,
        "elements_out": None,
        "neighbor_elements": None,
        "retained": None,
        "removed": None,
        "minimal_sha256": None,
        "neighbor_sha256": None,
        "trials": 0,
        "memo_hits": 0,
        "max_trials": int(max_trials),
        "timeout_s": float(timeout),
        "first_output_timeout_s": float(first_output_timeout),
        "fail_rc": int(fail_rc),
        "fail_match": fail_match or None,
        "unknown_reasons": [],
        "trial_log": [],
        "artifacts": {},
        "tree_guard": "unset",
        "oracle_argv": template,
    }


# Result claims are only true of a run that actually published its result.
_CLAIM_FIELDS = ("retained", "removed", "elements_out", "neighbor_elements",
                 "minimal_sha256", "neighbor_sha256")


def _clear_result_claims(report: dict) -> None:
    """Drop every result claim from a report whose verdict is not MINIMIZED.

    A publication failure used to leave retained/removed/elements_out behind on an
    UNKNOWN report, so the report asserted a reduction it never published.
    """
    for name in _CLAIM_FIELDS:
        report[name] = None
    report["artifacts"] = {}


def _publish_report(out_dir: Path, report: dict) -> None:
    _atomic_write_text(
        out_dir / "report.json",
        json.dumps(report, indent=2, sort_keys=True) + "\n")


def _next_run_id(out_dir: Path, material) -> str:
    """Content-derived id; a deterministic suffix keeps prior runs intact."""
    base = hashlib.sha256(
        json.dumps(material, sort_keys=True).encode("utf-8")).hexdigest()[:16]
    runs = out_dir / "runs"
    suffix = 0
    max_iter = 100_000
    while True:
        if suffix >= max_iter:
            raise RuntimeError(f"no free run id for {base} after {max_iter} suffixes")
        candidate = base if suffix == 0 else "%s-%d" % (base, suffix)
        if not (runs / candidate).exists():
            return candidate
        suffix += 1


def _publish_run(out_dir: Path, run_id: str, report: dict,
                 minimal_text, neighbor_text) -> None:
    """Publish the archived run, then the top-level pair, then the report.

    The top-level report is the commit point: it is written last. A crash before
    it leaves the run-start INCOMPLETE report in place, never an older verdict.
    If it cannot be written at all, the pair is restored to the previous one.
    """
    runs = out_dir / "runs"
    runs.mkdir(parents=True, exist_ok=True)
    final = runs / run_id
    tmp = runs / (".tmp-%s-%d" % (run_id, os.getpid()))
    if tmp.exists():
        shutil.rmtree(tmp, ignore_errors=True)
    tmp.mkdir()
    try:
        if minimal_text is not None:
            _atomic_write_text(tmp / "minimal.txt", minimal_text)
            _atomic_write_text(tmp / "neighbor.txt", neighbor_text)
        _atomic_write_text(
            tmp / "report.json",
            json.dumps(report, indent=2, sort_keys=True) + "\n")
        os.replace(tmp, final)
    finally:
        if tmp.exists():
            shutil.rmtree(tmp, ignore_errors=True)

    if minimal_text is not None:
        prior = _install_pair(out_dir, minimal_text, neighbor_text)
    else:
        prior = None
    try:
        _publish_report(out_dir, report)
    except OSError:
        # The report is the commit point: if it cannot be written, put the pair
        # back so no run that claims nothing has replaced a verified one.
        if prior is not None:
            _restore_pair([out_dir / name for name in PAIR_NAMES], prior)
        raise


def run(input_path: Path, out_dir: Path, template, *, fail_rc: int = 1,
        fail_match=None, timeout: float = 30.0, max_trials: int = 200,
        first_output_timeout: float = FIRST_OUTPUT_CEILING_S,
        workdir=None, capture: bool = False) -> "tuple[int, dict]":
    input_path = Path(input_path)
    out_dir = Path(out_dir)
    if int(fail_rc) <= 0:
        raise ValueError("--fail-rc must be > 0")
    out_dir.mkdir(parents=True, exist_ok=True)
    _assert_safe_outputs(out_dir)
    # Commit point 0: one writer per output directory. The refused writer touches
    # nothing, so the holder's report, pair and archive cannot be raced.
    lock_fd = _acquire_output_lock(out_dir)
    try:
        return _run_locked(
            input_path, out_dir, template, fail_rc=fail_rc, fail_match=fail_match,
            timeout=timeout, max_trials=max_trials,
            first_output_timeout=first_output_timeout, workdir=workdir,
            capture=capture)
    finally:
        _release_output_lock(lock_fd)


def _run_locked(input_path: Path, out_dir: Path, template, *, fail_rc: int,
                fail_match, timeout: float, max_trials: int,
                first_output_timeout: float, workdir, capture: bool
                ) -> "tuple[int, dict]":
    report = _report_skeleton(
        template, fail_rc=fail_rc, fail_match=fail_match, timeout=timeout,
        max_trials=max_trials, first_output_timeout=first_output_timeout)
    # Commit point 1: no consumer can read an older MINIMIZED report as current.
    _publish_report(out_dir, report)

    try:
        raw = input_path.read_bytes()
    except OSError as exc:
        report["verdict"] = UNKNOWN
        report["reason"] = "input-error:%s" % type(exc).__name__
        _clear_result_claims(report)
        _publish_report(out_dir, report)
        return EXIT_CODES[UNKNOWN], report

    input_sha = sha256_file_bytes(raw)
    run_id = _next_run_id(out_dir, {
        "input_sha256": input_sha,
        "oracle_argv": template,
        "fail_rc": int(fail_rc),
        "fail_match": fail_match or None,
        "timeout_s": float(timeout),
        "first_output_timeout_s": float(first_output_timeout),
        "max_trials": int(max_trials),
    })
    report["run_id"] = run_id
    report["input_sha256"] = input_sha
    report["reason"] = "run-incomplete"

    try:
        elements = load_elements_text(raw.decode("utf-8"))
    except UnicodeDecodeError as exc:
        report["verdict"] = UNKNOWN
        report["reason"] = "input-encoding:%s" % type(exc).__name__
        _clear_result_claims(report)
        _publish_report(out_dir, report)
        return EXIT_CODES[UNKNOWN], report
    candidate = out_dir / "candidate.txt"
    oracle = Oracle(template, candidate, fail_rc=fail_rc, fail_match=fail_match,
                    timeout=timeout, max_trials=max_trials,
                    first_output_timeout=first_output_timeout, workdir=workdir,
                    capture=capture)
    try:
        result = minimize(elements, oracle)
    except OSError as exc:
        report["verdict"] = UNKNOWN
        report["reason"] = "trial-io-error:%s" % type(exc).__name__
        report["tree_guard"] = oracle.tree_guard
        _clear_result_claims(report)
        _publish_run(out_dir, run_id, report, None, None)
        return EXIT_CODES[UNKNOWN], report

    report.update({
        "verdict": result.verdict,
        "reason": result.reason,
        "elements_in": result.elements_in,
        "elements_out": len(result.minimal) if result.minimal is not None else None,
        "neighbor_elements": len(result.neighbor) if result.neighbor is not None else None,
        "retained": result.minimal,
        "removed": (multiset_delta(elements, result.minimal)
                    if result.minimal is not None else None),
        "trials": result.trials,
        "memo_hits": result.memo_hits,
        "unknown_reasons": result.unknown_reasons,
        "trial_log": result.trial_log,
        "artifacts": {},
        "tree_guard": oracle.tree_guard,
    })

    # A degraded guard cannot certify 1-minimality over a tree it did not own.
    if (report["verdict"] == MINIMIZED
            and report["tree_guard"] not in _robust_guard_modes()):
        report["verdict"] = UNKNOWN
        report["reason"] = "tree-guard-degraded:%s" % report["tree_guard"]
        _clear_result_claims(report)

    minimal_text = neighbor_text = None
    if report["verdict"] == MINIMIZED:
        minimal_text = render(result.minimal)
        neighbor_text = render(result.neighbor)
        report["minimal_sha256"] = sha256_text(minimal_text)
        report["neighbor_sha256"] = sha256_text(neighbor_text)
        report["artifacts"] = {"minimal": "minimal.txt", "neighbor": "neighbor.txt"}

    try:
        _publish_run(out_dir, run_id, report, minimal_text, neighbor_text)
    except OSError as exc:
        report["verdict"] = UNKNOWN
        report["reason"] = "publish-error:%s" % type(exc).__name__
        # Nothing was published, so nothing about a reduction may be claimed.
        _clear_result_claims(report)
        # The archive is written before the pair, so it still holds the pre-failure
        # report. Correct it to the verdict the run actually reached: an archive
        # claiming MINIMIZED for a run that was never published is a second claim
        # path, and the pair it holds was never verified as installed.
        try:
            _publish_report(out_dir / "runs" / run_id, report)
        except OSError:
            pass
        _publish_report(out_dir, report)
        return EXIT_CODES[UNKNOWN], report
    return EXIT_CODES[report["verdict"]], report


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="delta_minimize.py",
        description=(
            "Bounded deterministic delta debugging. The oracle is the reproduction "
            "itself; a candidate FAILs only when it fails the same way. "
            "Exit codes are verdicts: 0 MINIMIZED, 1 UNKNOWN, 2 NO-REPRO, 3 USAGE. "
            "UNKNOWN means no claim was made (timeout, tool error, budget spent, "
            "or a failure whose signature does not match)."
        ),
        epilog=(
            "Example: python tools/delta_minimize.py --input case.txt --out-dir out "
            "--cmd '[\"py\",\"-3\",\"repro.py\",\"{case}\"]' --timeout 20 --max-trials 200"
        ),
    )
    parser.add_argument("--selftest", action="store_true",
                        help="run the built-in positive/negative/unknown arms and exit")
    parser.add_argument("--input", help="file of candidate elements, one per line")
    parser.add_argument("--out-dir", help="directory for report.json + artifacts")
    parser.add_argument("--cmd", help="oracle command as a JSON argv array; must contain {case}")
    parser.add_argument("--cmd-file", help="file containing the JSON argv array")
    parser.add_argument("--timeout", type=float, default=30.0,
                        help="per-trial wall-clock timeout for the whole process tree "
                             "(default 30)")
    parser.add_argument("--first-output-timeout", type=float,
                        default=FIRST_OUTPUT_CEILING_S,
                        help="per-trial silence ceiling, capped by --timeout; "
                             "no output by then is a timeout (default 10)")
    parser.add_argument("--max-trials", type=int, default=200,
                        help="hard cap on oracle executions (default 200)")
    parser.add_argument("--fail-rc", type=int, default=1,
                        help="exit code that means the failure reproduced "
                             "(default 1; must be > 0)")
    parser.add_argument("--fail-match", default=None,
                        help="substring that must appear in output for FAIL; "
                             "absent means UNKNOWN, never FAIL")
    parser.add_argument("--cwd", default=None, help="working directory for the oracle")
    parser.add_argument("--capture-output", action="store_true",
                        help="keep 400 chars of the failing trial output in report.json")
    return parser


def main(argv=None) -> int:
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except (AttributeError, OSError):
        pass

    parser = build_parser()
    args = parser.parse_args(argv)

    if args.selftest:
        return selftest()

    missing = [name for name, value in
               (("--input", args.input), ("--out-dir", args.out_dir)) if not value]
    if missing:
        parser.error("missing required argument(s): %s" % ", ".join(missing))

    try:
        template = _parse_cmd(args.cmd, args.cmd_file)
    except (ValueError, OSError) as exc:
        print("delta_minimize: USAGE: %s" % exc, file=sys.stderr)
        return EXIT_CODES[USAGE]

    if not math.isfinite(args.timeout) or args.timeout <= 0:
        print("delta_minimize: USAGE: --timeout must be finite and > 0",
              file=sys.stderr)
        return EXIT_CODES[USAGE]
    if not math.isfinite(args.first_output_timeout) or args.first_output_timeout <= 0:
        print("delta_minimize: USAGE: --first-output-timeout must be finite and > 0",
              file=sys.stderr)
        return EXIT_CODES[USAGE]
    if args.max_trials < 3:
        print("delta_minimize: USAGE: --max-trials must be >= 3", file=sys.stderr)
        return EXIT_CODES[USAGE]
    if args.fail_rc <= 0:
        print("delta_minimize: USAGE: --fail-rc must be > 0", file=sys.stderr)
        return EXIT_CODES[USAGE]

    try:
        rc, report = run(Path(args.input), Path(args.out_dir), template,
                         fail_rc=args.fail_rc, fail_match=args.fail_match,
                         timeout=args.timeout, max_trials=args.max_trials,
                         first_output_timeout=args.first_output_timeout,
                         workdir=args.cwd, capture=args.capture_output)
    except (OSError, ValueError) as exc:
        # Fail closed: an unreadable input, unsafe output path or unwritable
        # out-dir is not a verdict.
        print("delta_minimize: UNKNOWN: %s: %s"
              % (type(exc).__name__, str(exc)), file=sys.stderr)
        return EXIT_CODES[UNKNOWN]

    print(json.dumps(report, indent=2, sort_keys=True))
    return rc


# --------------------------------------------------------------------------- #
# selftest -- the three arms the lane's acceptance names, plus the falsifiers
# --------------------------------------------------------------------------- #

class SelftestFailure(AssertionError):
    pass


def _expect(cond, message):
    if not cond:
        raise SelftestFailure(message)


_ORACLE = r'''import pathlib, sys, time
mode = sys.argv[2]
text = pathlib.Path(sys.argv[1]).read_text(encoding="utf-8")
if mode == "toxic":
    sys.exit(1 if "TOXIC" in text.splitlines() else 0)
if mode == "always":
    sys.exit(1)
if mode == "pair":
    lines = text.splitlines()
    sys.exit(1 if ("TOXIC" in lines and "TAINT" in lines) else 0)
if mode == "hang":
    time.sleep(5)
    sys.exit(1)
if mode == "signature":
    if "TOXIC" in text.splitlines():
        print("BOOM-REAL-SIGNATURE")
        sys.exit(1)
    sys.exit(0)
if mode == "error":
    sys.exit(9)
raise SystemExit("unknown mode")
'''

_NOISE = ["alpha", "bravo", "charlie", "delta", "echo", "foxtrot",
          "golf", "hotel", "india", "juliett", "kilo"]


def _write(path: Path, text: str):
    path.write_text(text, encoding="utf-8", newline="\n")


def _cli(args, expect_rc=None):
    """Drive the real console entry point as a subprocess."""
    proc = hidden_run([sys.executable, str(Path(__file__).resolve())] + args,
                          capture_output=True, text=True, encoding="utf-8",
                          errors="replace", timeout=120)
    if expect_rc is not None and proc.returncode != expect_rc:
        raise SelftestFailure("expected rc=%d got %d: %s"
                              % (expect_rc, proc.returncode, proc.stderr.strip()[:300]))
    report = None
    if proc.stdout.strip().startswith("{"):
        report = json.loads(proc.stdout)
    return proc.returncode, report, proc


def selftest() -> int:
    root = Path(tempfile.mkdtemp(prefix="delta-min-selftest-"))
    try:
        return _selftest_root(root)
    finally:
        shutil.rmtree(root, ignore_errors=True)


def _selftest_root(root: Path) -> int:
    oracle_py = root / "oracle.py"
    _write(oracle_py, _ORACLE)

    def cmd(mode):
        return json.dumps([sys.executable, str(oracle_py), "{case}", mode])

    def fixture(name, elements):
        p = root / name
        _write(p, render(elements))
        return p

    results = []

    def arm(name, fn):
        try:
            detail = fn()
            results.append(True)
            print("arm %-32s PASS  %s" % (name, detail))
        except SelftestFailure as exc:
            results.append(False)
            print("arm %-32s FAIL  %s" % (name, exc))

    # 1. positive: reduce to the single toxic line, keep a passing neighbour
    def positive():
        toxic_case = _NOISE[:5] + ["TOXIC"] + _NOISE[5:]
        inp = fixture("positive.txt", toxic_case)
        out = root / "out-positive"
        rc1, rep1, _ = _cli(["--input", str(inp), "--out-dir", str(out),
                             "--cmd", cmd("toxic"), "--timeout", "20",
                             "--max-trials", "200"], expect_rc=0)
        _expect(rep1 and rep1["verdict"] == MINIMIZED, "verdict not MINIMIZED")
        _expect(rep1["retained"] == ["TOXIC"], "retained=%r" % (rep1["retained"],))
        _expect(rep1["neighbor_elements"] == 0, "neighbour not the empty removal")
        _expect(rep1["elements_in"] == 12, "elements_in=%r" % rep1["elements_in"])

        # the pair must be independently re-runnable: minimal fails, neighbour passes
        minimal_py = out / "minimal.txt"
        neighbor_py = out / "neighbor.txt"
        fail_rc, _, _ = _cli(["--input", str(minimal_py), "--out-dir", str(root / "o-m"),
                              "--cmd", cmd("toxic"), "--timeout", "20"], expect_rc=0)
        _expect((root / "o-m" / "report.json").exists(), "no minimal re-run report")
        pass_rc, _, _ = _cli(["--input", str(neighbor_py), "--out-dir", str(root / "o-n"),
                              "--cmd", cmd("toxic"), "--timeout", "20"], expect_rc=2)
        _expect(pass_rc == 2, "neighbour did not pass as a full case")

        # determinism: a second run reports the identical reduction, byte for byte
        out2 = root / "out-positive-2"
        _, rep2, _ = _cli(["--input", str(inp), "--out-dir", str(out2),
                           "--cmd", cmd("toxic"), "--timeout", "20",
                           "--max-trials", "200"], expect_rc=0)
        _expect(rep1["trials"] == rep2["trials"], "trial count not deterministic")
        _expect(rep1["retained"] == rep2["retained"], "reduction not deterministic")
        _expect(rep1["minimal_sha256"] == rep2["minimal_sha256"], "minimal bytes differ")
        _expect(rep1["neighbor_sha256"] == rep2["neighbor_sha256"], "neighbour bytes differ")
        return "12->1 elements, %d trials, neighbour=0 elements, deterministic" % rep1["trials"]

    # 2. negative: the predicate is gone from the input -> no reproduction, no claim
    def negative_no_repro():
        inp = fixture("negative.txt", _NOISE)  # no TOXIC at all
        out = root / "out-negative"
        rc, rep, _ = _cli(["--input", str(inp), "--out-dir", str(out),
                           "--cmd", cmd("toxic"), "--timeout", "20"], expect_rc=2)
        _expect(rep["verdict"] == NO_REPRO, "verdict=%r" % rep["verdict"])
        _expect(not (out / "minimal.txt").exists(), "wrote minimal.txt without a failure")
        _expect(rep["elements_out"] is None, "claimed an element count")
        return "rc=2 NO-REPRO, no artifact written"

    # 3. negative: the oracle ignores the case (predicate removed) -> UNKNOWN
    def negative_unconditional():
        inp = fixture("uncond.txt", _NOISE[:4])
        out = root / "out-uncond"
        rc, rep, _ = _cli(["--input", str(inp), "--out-dir", str(out),
                           "--cmd", cmd("always"), "--timeout", "20",
                           "--max-trials", "60"], expect_rc=1)
        _expect(rep["verdict"] == UNKNOWN, "verdict=%r" % rep["verdict"])
        _expect("no-passing-neighbour" in rep["reason"], "reason=%r" % rep["reason"])
        _expect(not (out / "minimal.txt").exists(), "false PASS artifact written")
        return "rc=1 UNKNOWN (%s), no artifact" % rep["reason"]

    # 4. unknown: timeout is UNKNOWN, never PASS and never FAIL
    def unknown_timeout():
        inp = fixture("hang.txt", _NOISE[:4])
        out = root / "out-hang"
        rc, rep, _ = _cli(["--input", str(inp), "--out-dir", str(out),
                           "--cmd", cmd("hang"), "--timeout", "0.4"], expect_rc=1)
        _expect(rep["verdict"] == UNKNOWN, "verdict=%r" % rep["verdict"])
        _expect(rep["reason"] == "first-trial:timeout", "reason=%r" % rep["reason"])
        return "rc=1 UNKNOWN, reason=timeout"

    # 5. unknown: tool error fails closed
    def unknown_tool_error():
        inp = fixture("error.txt", _NOISE[:4])
        out = root / "out-error"
        rc, rep, _ = _cli(["--input", str(inp), "--out-dir", str(out),
                           "--cmd", cmd("error"), "--timeout", "20"], expect_rc=1)
        _expect(rep["reason"] == "first-trial:unexpected-rc:9", "reason=%r" % rep["reason"])
        return "rc=1 UNKNOWN, reason=unexpected-rc:9"

    # 6. unknown: a different failure is not the same failure
    def unknown_signature():
        inp = fixture("sig.txt", _NOISE[:3] + ["TOXIC"])
        out = root / "out-sig"
        rc, rep, _ = _cli(["--input", str(inp), "--out-dir", str(out),
                           "--cmd", cmd("signature"), "--timeout", "20",
                           "--fail-match", "SOME-OTHER-SIGNATURE"], expect_rc=1)
        _expect(rep["reason"] == "first-trial:signature-mismatch", "reason=%r" % rep["reason"])
        return "rc=1 UNKNOWN, reason=signature-mismatch"

    # 6b. positive: a signature that MATCHES is a FAIL, not UNKNOWN.
    # This is the arm that a "disable fail-match" mutation must turn red.
    def positive_fail_match():
        inp = fixture("sig-match.txt", _NOISE[:3] + ["TOXIC"])
        out = root / "out-sig-match"
        rc, rep, _ = _cli(["--input", str(inp), "--out-dir", str(out),
                           "--cmd", cmd("signature"), "--timeout", "20",
                           "--fail-match", "BOOM-REAL-SIGNATURE"], expect_rc=0)
        _expect(rep["verdict"] == MINIMIZED, "verdict=%r" % rep["verdict"])
        _expect(rep["retained"] == ["TOXIC"], "retained=%r" % (rep["retained"],))
        return "rc=0 MINIMIZED, matching signature retained"

    # 7. unknown: the trial budget is a real ceiling, not a suggestion
    def unknown_budget():
        inp = fixture("budget.txt", _NOISE[:5] + ["TOXIC"] + _NOISE[5:])
        out = root / "out-budget"
        rc, rep, _ = _cli(["--input", str(inp), "--out-dir", str(out),
                           "--cmd", cmd("toxic"), "--timeout", "20",
                           "--max-trials", "3"], expect_rc=1)
        _expect(rep["verdict"] == UNKNOWN, "verdict=%r" % rep["verdict"])
        _expect(rep["reason"].startswith("budget-exhausted"), "reason=%r" % rep["reason"])
        _expect(rep["trials"] <= 3, "trials=%r exceeded the cap" % rep["trials"])
        return "rc=1 UNKNOWN after %d trials (cap 3)" % rep["trials"]

    # 8. positive: a failed SECOND pair write restores the previous verified pair
    def positive_pair_commit():
        if os.name != "nt":
            return "skipped: no portable second-write failure injection"
        inp = fixture("pair-commit.txt", _NOISE[:3] + ["TOXIC"])
        out = root / "out-pair-commit"
        rc1, rep1, _ = _cli(["--input", str(inp), "--out-dir", str(out),
                             "--cmd", cmd("toxic"), "--timeout", "20"], expect_rc=0)
        _expect(rep1 and rep1["verdict"] == MINIMIZED, "first run did not minimize")
        minimal_before = (out / "minimal.txt").read_bytes()
        neighbor_before = (out / "neighbor.txt").read_bytes()
        os.chmod(out / "neighbor.txt", stat.S_IREAD)   # Windows refuses the replace
        try:
            inp2 = fixture("pair-commit-2.txt", _NOISE[:3] + ["TOXIC", "TAINT"])
            rc2, rep2, _ = _cli(["--input", str(inp2), "--out-dir", str(out),
                                 "--cmd", cmd("pair"), "--timeout", "20"],
                                expect_rc=1)
        finally:
            os.chmod(out / "neighbor.txt", stat.S_IWRITE)
        _expect(rep2["verdict"] == UNKNOWN, "verdict=%r" % rep2["verdict"])
        _expect(rep2["reason"].startswith("publish-error:"), "reason=%r" % rep2["reason"])
        _expect((out / "minimal.txt").read_bytes() == minimal_before,
                "the previous minimal.txt was left overwritten")
        _expect((out / "neighbor.txt").read_bytes() == neighbor_before,
                "the previous neighbor.txt changed")
        return "second write failed; previous pair byte-identical"

    # 9. positive: a failed REPORT commit restores the pair and never lets the
    #    previous MINIMIZED report look current. Without this arm the restore at
    #    _publish_run's except had no control at all - it was prose (T-02).
    def positive_report_commit():
        inp = fixture("report-commit.txt", _NOISE[:3] + ["TOXIC"])
        out = root / "out-report-commit"
        # Prior verified pair written by hand, so ANY mutation by the failing run
        # is observable (an earlier draft compared two runs that minimized to the
        # same bytes and the arm could not fail - checked, fixed).
        out.mkdir(parents=True, exist_ok=True)
        minimal_before = b"OLD-MINIMAL\n"
        neighbor_before = b"OLD-NEIGHBOR\n"
        (out / "minimal.txt").write_bytes(minimal_before)
        (out / "neighbor.txt").write_bytes(neighbor_before)
        prior_report = json.dumps({
            "verdict": MINIMIZED,
            "run_id": "prior-run",
            "version": "1.0.0",
            "minimal_sha256": sha256_file_bytes(minimal_before),
            "neighbor_sha256": sha256_file_bytes(neighbor_before),
        }, indent=2, sort_keys=True) + "\n"
        (out / "report.json").write_text(prior_report, encoding="utf-8")
        report_before = (out / "report.json").read_bytes()

        # Inject the failure in a subprocess that imports the SHIPPED module and
        # fails only the final (MINIMIZED) report write, so the pair install has
        # already landed when the error escapes.
        boot = (
            "import importlib.util, sys, json\n"
            "spec = importlib.util.spec_from_file_location('dm', r'%s')\n"
            "dm = importlib.util.module_from_spec(spec)\n"
            "sys.modules['dm'] = dm\n"
            "spec.loader.exec_module(dm)\n"
            "orig = dm._publish_report\n"
            "def boom(out_dir, report):\n"
            "    if report.get('verdict') == 'MINIMIZED':\n"
            "        raise OSError('injected report-commit failure')\n"
            "    return orig(out_dir, report)\n"
            "dm._publish_report = boom\n"
            "sys.exit(dm.main(sys.argv[1:]))\n"
        ) % str(Path(__file__).resolve())
        inp2 = fixture("report-commit-2.txt", _NOISE[:3] + ["TOXIC", "TAINT"])
        proc = hidden_run(
            [sys.executable, "-c", boot, "--input", str(inp2), "--out-dir", str(out),
             "--cmd", cmd("toxic"), "--timeout", "20"],
            capture_output=True, text=True, encoding="utf-8", errors="replace",
            timeout=120)
        _expect(proc.returncode != 0, "rc=0 although the report commit failed")
        blob = (proc.stdout or "") + (proc.stderr or "")
        _expect("injected report-commit failure" in blob or "publish-error" in blob,
                "failure did not surface: %r" % blob[-200:])
        _expect((out / "minimal.txt").read_bytes() == minimal_before,
                "the pair was left changed after a failed report commit")
        _expect((out / "neighbor.txt").read_bytes() == neighbor_before,
                "neighbor.txt was left changed after a failed report commit")
        after = json.loads((out / "report.json").read_text(encoding="utf-8"))
        # A caught publish failure is reported, not hidden: UNKNOWN with a
        # publish-error reason. INCOMPLETE is the *crash* case, where the
        # run-start report survives because the process never wrote another.
        _expect(after["verdict"] == "UNKNOWN",
                "report.json is %r, expected UNKNOWN" % after["verdict"])
        _expect(str(after.get("reason", "")).startswith("publish-error"),
                "reason=%r" % (after.get("reason"),))
        _expect(after["verdict"] != json.loads(report_before)["verdict"],
                "the previous MINIMIZED report survived a failed commit")
        leftovers = [p.name for p in out.parent.rglob(".tmp-*")]
        _expect(not leftovers, "temp survived: %r" % (leftovers,))
        return "report commit failed; pair byte-identical, report=UNKNOWN(publish-error)"

    # 10. the entry point's own contract is documented
    def help_contract():
        proc = hidden_run([sys.executable, str(Path(__file__).resolve()), "--help"],
                              capture_output=True, text=True, encoding="utf-8",
                              errors="replace", timeout=30)
        _expect(proc.returncode == 0, "rc=%d" % proc.returncode)
        for token in ("MINIMIZED", "UNKNOWN", "NO-REPRO", "{case}"):
            _expect(token in proc.stdout, "--help does not name %s" % token)
        return "rc=0, verdicts and {case} documented"

    arm("positive-minimize", positive)
    arm("negative-predicate-removed", negative_no_repro)
    arm("negative-unconditional", negative_unconditional)
    arm("unknown-timeout", unknown_timeout)
    arm("unknown-tool-error", unknown_tool_error)
    arm("unknown-signature-mismatch", unknown_signature)
    arm("positive-signature-match", positive_fail_match)
    arm("unknown-budget-exhausted", unknown_budget)
    arm("positive-pair-commit", positive_pair_commit)
    arm("positive-report-commit-rollback", positive_report_commit)
    arm("help-contract", help_contract)

    if all(results):
        print("DELTA-MINIMIZE-SELFTEST PASS (%d/%d arms)" % (len(results), len(results)))
        return 0
    print("DELTA-MINIMIZE-SELFTEST FAIL (%d/%d arms)"
          % (sum(1 for r in results if r), len(results)))
    return 1


if __name__ == "__main__":
    sys.exit(main())
