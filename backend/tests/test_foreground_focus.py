"""The Explorer nudge must reach the SPECIFIC window, with the SPECIFIC calls.

Both arms used to print their findings and `return True`: a printout cannot
fail, so the two functions the owner's "Open in folder" click depends on had no
arm at all. They also slept 2 s and required a real Explorer window, so the
only way to know they worked was a human reading stdout.

Here the Win32 calls are what is observed: `ctypes.windll` is replaced by a
recorder, so `_raise_hwnd_foreground` runs its REAL body and every call it makes
is asserted against the window handle `focus_explorer_window` resolved — and
against nothing else.
"""

from __future__ import annotations

import os

import pytest

import utils
from utils import focus_explorer_window, nudge_explorer_foreground

pytestmark = pytest.mark.skipif(
    os.name != "nt", reason="focus/nudge drive Win32 only (utils returns False elsewhere)"
)

# The window the title lookup "found" (a CHILD window) and its top-level owner.
MATCHED = 0x1001
ROOT = 0x2002
FG_HWND = 0x3003
FG_THREAD = 4242
MY_THREAD = 99


class _FakeUser32:
    """Records every Win32 call the production code makes."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, tuple]] = []

    def _rec(self, name: str, *args):
        self.calls.append((name, args))
        return 1

    def GetAncestor(self, hwnd, flag):
        self.calls.append(("GetAncestor", (hwnd, flag)))
        return ROOT if hwnd == MATCHED else 0

    def GetWindowThreadProcessId(self, hwnd, _ref):
        self.calls.append(("GetWindowThreadProcessId", (hwnd,)))
        return FG_THREAD if hwnd == FG_HWND else 0

    def GetForegroundWindow(self):
        self.calls.append(("GetForegroundWindow", ()))
        return FG_HWND

    def AllowSetForegroundWindow(self, who):
        return self._rec("AllowSetForegroundWindow", who)

    def AttachThreadInput(self, attach_to, attach_from, attach):
        return self._rec("AttachThreadInput", attach_to, attach_from, attach)

    def keybd_event(self, vk, scan, flags, extra):
        return self._rec("keybd_event", vk, scan, flags, extra)

    def ShowWindow(self, hwnd, cmd):
        return self._rec("ShowWindow", hwnd, cmd)

    def BringWindowToTop(self, hwnd):
        return self._rec("BringWindowToTop", hwnd)

    def SwitchToThisWindow(self, hwnd, alt):
        return self._rec("SwitchToThisWindow", hwnd, alt)

    def SetForegroundWindow(self, hwnd):
        return self._rec("SetForegroundWindow", hwnd)

    def SetWindowPos(self, hwnd, insert_after, x, y, cx, cy, flags):
        return self._rec("SetWindowPos", hwnd, insert_after, x, y, cx, cy, flags)


class _FakeKernel32:
    def __init__(self, calls: list[tuple[str, tuple]]) -> None:
        self.calls = calls

    def GetCurrentThreadId(self):
        self.calls.append(("GetCurrentThreadId", ()))
        return MY_THREAD


class _FakeWindll:
    def __init__(self, user32: _FakeUser32, kernel32: _FakeKernel32) -> None:
        self.user32 = user32
        self.kernel32 = kernel32


@pytest.fixture
def win32(monkeypatch):
    """A recorder standing in for the real desktop, installed as ctypes.windll."""
    import ctypes

    user32 = _FakeUser32()
    kernel32 = _FakeKernel32(user32.calls)
    monkeypatch.setattr(ctypes, "windll", _FakeWindll(user32, kernel32))
    monkeypatch.setattr(utils, "_explorer_hwnd_by_title", lambda folder, item=None: MATCHED)
    return user32


def test_foreground_focus(win32):
    folder = "C:\\fake\\Downloads"
    assert focus_explorer_window(folder, "clip.mp4") is True

    calls = win32.calls
    named = [c for c in calls if c[0] != "GetForegroundWindow" and c[0] != "GetCurrentThreadId"]

    # The lookup found MATCHED, and the RAISE was aimed at its top-level owner.
    assert ("GetAncestor", (MATCHED, 2)) in calls
    for name in ("ShowWindow", "BringWindowToTop", "SetForegroundWindow"):
        assert any(c[0] == name and c[1][0] == ROOT for c in calls), (
            f"{name} was never applied to the resolved root window 0x{ROOT:x}: "
            f"{[c for c in calls if c[0] == name]}"
        )
    assert ("SetForegroundWindow", (ROOT,)) in calls
    assert ("BringWindowToTop", (ROOT,)) in calls
    assert ("ShowWindow", (ROOT, 9)) in calls  # SW_RESTORE
    assert ("ShowWindow", (ROOT, 5)) in calls  # SW_SHOW
    assert ("SwitchToThisWindow", (ROOT, True)) in calls

    # No window call may name the child handle the title lookup returned.
    for name, args in named:
        if name in ("SetForegroundWindow", "BringWindowToTop", "ShowWindow", "SwitchToThisWindow"):
            assert args[0] != MATCHED, f"{name} was aimed at the child window, not its root"

    # The foreground lock is defeated: the ALT tap and the thread input attach
    # (and its detach) are the mechanism, and both must reach the foreground
    # thread this desktop reported.
    assert ("keybd_event", (0x12, 0, 0, 0)) in calls
    assert ("keybd_event", (0x12, 0, 0x0002, 0)) in calls
    assert ("AttachThreadInput", (MY_THREAD, FG_THREAD, True)) in calls
    assert ("AttachThreadInput", (MY_THREAD, FG_THREAD, False)) in calls, (
        "thread input was attached and never released — the foreground thread "
        "stays bound to the API thread"
    )

    # z-order restore: topmost then immediately not-topmost (a raise, not a pin).
    spos = [c[1] for c in calls if c[0] == "SetWindowPos"]
    assert [s[1] for s in spos] == [-1, -2], spos
    assert all(s[0] == ROOT for s in spos), spos
    assert spos[0][2:6] == (0, 0, 0, 0) and spos[0][6] == 0x0002 | 0x0001 | 0x0040


def test_nudge_explorer(monkeypatch):
    folder = "C:\\fake\\Desktop"
    item = "thumb.jpg"
    attempt_log: list[tuple[str, str | None]] = []
    sleeps: list[float] = []
    outcomes = iter([False, False, True])

    def fake_focus(path, name=None):
        attempt_log.append((path, name))
        return next(outcomes)

    monkeypatch.setattr(utils, "focus_explorer_window", fake_focus)
    monkeypatch.setattr(
        utils, "time", type("_Clock", (), {"sleep": staticmethod(lambda s: sleeps.append(s))})
    )

    assert nudge_explorer_foreground(folder, item, attempts=5, delay=0.1) is None

    # The retry STOPS at the first success: three attempts, same target each time.
    assert attempt_log == [(folder, item)] * 3, (
        f"the nudge called focus {attempt_log} — it must retry the same target "
        "and stop the moment one lands"
    )
    # ...and it slept only BETWEEN attempts, never after the successful one.
    assert sleeps == [0.1, 0.1], f"slept {sleeps}; expected 2 waits between 3 attempts"

    # A first-attempt success costs exactly one call and zero waiting.
    monkeypatch.setattr(utils, "focus_explorer_window", lambda path, name=None: True)
    sleeps.clear()
    nudge_explorer_foreground(folder, None, attempts=5, delay=0.1)
    assert sleeps == [], f"a first-attempt success still waited {sleeps}"
