"""The CUDA runtime DLLs the ASR child needs must be reachable AFTER
`_ensure_cuda_libs()`, including the cu13 wheels' arch level.

WHY THIS TEST EXISTS (measured 2026-11-13/14, 22 occurrences in `worker.log`):

    Could not locate cublasLt64_13.dll. Please make sure it is in your library path!
    Invalid handle. Cannot load symbol cublasLtGetVersion
    child cost: io 7393.2 MB ... rc=3221226505

`rc=3221226505` is `0xC0000409` STATUS_STACK_BUFFER_OVERRUN — a FAIL-FAST abort,
so the child died AFTER paying a whole 7.4 GB decode and a 416 MB model read,
every time it reached CUDA inference. The DLL was installed all along, at
`nvidia/cu13/bin/x86_64/cublasLt64_13.dll`; the old code only searched
`nvidia/<pkg>/bin` for six package names that do not include `cu13`, and it only
set PATH — which Python 3.8+ ignores when resolving a DLL's DEPENDENCIES.

The test is written as two arms on purpose. The NEGATIVE arm is the one that
would have caught this bug: a test that only asserts "after the call the DLL
loads" passes on a box where the DLL happened to already be findable.
"""
from __future__ import annotations

import ctypes
import importlib
import os
import sys
from pathlib import Path

import pytest

pytestmark = pytest.mark.skipif(os.name != "nt", reason="Windows DLL loading only")


def _fresh_module():
    """Re-import so module-level state cannot make the negative arm lie."""
    sys.modules.pop("services.archive_transcribe", None)
    return importlib.import_module("services.archive_transcribe")


def test_cublaslt13_loads_only_after_ensure_cuda_libs():
    dll = "cublasLt64_13.dll"
    # Find the wheel that ships it. If this box has no cu13 wheel the whole
    # premise is absent — say so instead of passing silently.
    installed = [
        p
        for root in sys.path
        for p in Path(root).glob(f"nvidia/cu13/bin/*/{dll}")
        if p.is_file()
    ]
    if not installed:
        pytest.skip(f"no cu13 wheel on this box (looked for nvidia/cu13/bin/*/{dll})")

    at = _fresh_module()

    # NEGATIVE ARM: before the fix runs, the loader must NOT find it. If it does,
    # something else put the directory in the search path and this test proves
    # nothing about `_ensure_cuda_libs`.
    try:
        ctypes.WinDLL(dll)
    except OSError:
        pass
    else:
        pytest.fail(
            f"{dll} was already loadable before _ensure_cuda_libs() — the negative "
            "arm cannot distinguish the fix from the environment"
        )

    # POSITIVE ARM: the function must make the exact DLL the crash named loadable
    # BY NAME, and must keep its add_dll_directory handles alive to do it.
    at._ensure_cuda_libs()

    assert at._CUDA_DLL_HANDLES, (
        "add_dll_directory handles were not retained — CPython drops the "
        "directory when the returned object is collected, so the load would "
        "succeed here and fail moments later in the real child"
    )
    ctypes.WinDLL(dll)  # raises OSError if the fix does not work
