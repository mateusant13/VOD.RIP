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


def run(args, **kw: Any):
    return subprocess.run(args, **kwargs(**kw))


def Popen(args, **kw: Any):  # noqa: N802 - mirrors subprocess.Popen
    return subprocess.Popen(args, **kwargs(**kw))


def call(args, **kw: Any):
    return subprocess.call(args, **kwargs(**kw))


def check_call(args, **kw: Any):
    return subprocess.check_call(args, **kwargs(**kw))


def check_output(args, **kw: Any):
    return subprocess.check_output(args, **kwargs(**kw))
