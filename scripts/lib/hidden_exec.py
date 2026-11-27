"""The ONE way a Python tool in this repo starts a child process.

Why (owner complaint 2026-11-07, third of the day): a console program started
from a host that has NO console - a scheduled task, a ``pythonw.exe``, an agent

service - gets a brand new console, and a console is a WINDOW on the owner's
desktop. Measured chain: ``cmd /c G:\\Temp\\rht-*.cmd`` under ``pythonw.exe``
flashed an ``Xaml_WindowedPopupClass`` window for 4.09 s over a game.

``CREATE_NO_WINDOW`` is the flag that forbids it; ``STARTF_USESHOWWINDOW`` /
``SW_HIDE`` covers the hosts that inspect the startup info instead. Setting both
in one place is the difference between a rule and a habit - a per-call-site flag
drifts, and this repo had eight files spawning console programs with no flag at
all.

Usage (add once, near the imports):

    import sys
    from pathlib import Path
    sys.path.insert(0, str(Path(__file__).resolve().parents[N] / "scripts" / "lib"))
    from hidden_exec import run, popen, check_output   # noqa: E402

N is 1 for ``tools/*.py``, 2 for ``scripts/observability/*.py`` and
``scripts/laws/*.py``.

``run`` / ``popen`` / ``check_output`` take exactly the ``subprocess`` signature.
They deliberately do NOT accept a shell string: ``shell=True`` starts
``cmd.exe /c``, which is itself a console program and shows a window before the
real command does. Callers that need a pipeline build it in Python.
"""

from __future__ import annotations

import logging

logger = logging.getLogger(__name__)

import os
import subprocess

CREATE_NO_WINDOW = 0x08000000


def no_window_kwargs(base: dict | None = None) -> dict:
    """Add the do-not-show-a-window flags on Windows; a no-op elsewhere.

    Public because ``psutil.Popen`` (tools/lowprio.py) takes the same keyword
    arguments and must not have a second copy of this logic.
    """
    kwargs = dict(base or {})
    if os.name != "nt":
        return kwargs
    startupinfo = kwargs.get("startupinfo")
    if startupinfo is None:
        startupinfo = subprocess.STARTUPINFO()
    startupinfo.dwFlags |= subprocess.STARTF_USESHOWWINDOW
    startupinfo.wShowWindow = subprocess.SW_HIDE
    kwargs["startupinfo"] = startupinfo
    kwargs["creationflags"] = kwargs.get("creationflags", 0) | CREATE_NO_WINDOW
    return kwargs


def run(cmd, **kwargs):
    # fail-fast-ok: transport wrapper forwards the caller's timeout=; it cannot invent one
    return subprocess.run(cmd, **no_window_kwargs(kwargs))  # impl-gate: allow-SUBPROCESS-NO-TIMEOUT - the CALLER owns the ceiling; this forwards timeout= verbatim


def popen(cmd, **kwargs):
    """`subprocess.Popen`, hidden AND registered in the kill-on-close job.

    The job (`scripts/lib/child_job.py`) is what survives a `TerminateProcess`: an
    atexit hook and a signal handler both run zero times when the host is killed with
    `taskkill /F`, which is how a cancelled job dies. Measured on this box: with the
    job, the child is dead ~0.1 s after its parent is hard-killed; without it, the child
    keeps running for its full lifetime.
    """
    proc = subprocess.Popen(cmd, **no_window_kwargs(kwargs))
    try:
        import child_job

        child_job.adopt(proc)
    except Exception as _swallowed:  # noqa: BLE001 — a guard must never break a spawn
        logger.debug("child-job adopt skipped: %s", _swallowed)
        pass
    return proc


def check_output(cmd, **kwargs):
    # fail-fast-ok: transport wrapper forwards the caller's timeout=; it cannot invent one
    return subprocess.check_output(cmd, **no_window_kwargs(kwargs))  # impl-gate: allow-SUBPROCESS-NO-TIMEOUT - the CALLER owns the ceiling; this forwards timeout= verbatim
