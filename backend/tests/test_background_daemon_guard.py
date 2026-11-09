"""The background daemon's singleton mutex is what keeps the app's every dev
reload from paying a full backend import.

MEASURED 2026-11-09 (stutter DMs dm-0301186701 / dm-14b5cf2e: io 8.7-9.7 MB/s
with `creation` in the signal set): the guard refused NOTHING — a losing spawn
took 3 488 ms, printed the app's own import banner, and background.log showed
ten "background daemon starting" lines in one minute. Two silent defects: the
error was read with `kernel32.GetLastError()` through a non-`use_last_error`
handle, and the returned handle was discarded so the named object lost its last
handle as soon as the function returned.
"""
from __future__ import annotations

import uuid

import pytest

if __import__("os").name != "nt":  # pragma: no cover - Windows-only guard
    pytest.skip("Windows named-mutex guard", allow_module_level=True)

from background_server import _singleton_mutex_held  # noqa: E402


def _close(handle) -> None:
    if handle:
        import ctypes
        from ctypes import wintypes

        k32 = ctypes.WinDLL("kernel32")
        k32.CloseHandle.argtypes = [wintypes.HANDLE]  # never truncate a handle
        k32.CloseHandle(handle)


def test_second_holder_sees_the_mutex():
    """First call creates, second call must see ERROR_ALREADY_EXISTS.

    Uses its OWN mutex name so a pytest run can never make the real daemon
    refuse to start; the handle is closed afterwards for the same reason.
    """
    import background_server as b

    name = rf"Local\VODRIP.test-guard.{uuid.uuid4().hex}"
    try:
        assert _singleton_mutex_held(name) is False, "the first holder creates it"
        assert _singleton_mutex_held(name) is True, (
            "a second holder must be refused — this is the arm that was broken"
        )
    finally:
        _close(b._MUTEX_HANDLE)
        b._MUTEX_HANDLE = None


def test_the_handle_is_kept_alive():
    """The object must outlive the call: a discarded handle releases the name.

    A daemon that keeps running and then has its mutex object collected is
    back to refusing nothing, which is exactly the state that produced the
    restart loop.
    """
    import background_server as b

    name = rf"Local\VODRIP.test-guard.{uuid.uuid4().hex}"
    try:
        assert _singleton_mutex_held(name) is False
        assert b._MUTEX_HANDLE, "the handle must be retained at module scope"
        assert _singleton_mutex_held(name) is True, (
            "with the handle alive, the same process must still see the object"
        )
    finally:
        _close(b._MUTEX_HANDLE)
        b._MUTEX_HANDLE = None
