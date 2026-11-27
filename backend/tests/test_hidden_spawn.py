"""Every backend spawn is a hidden spawn.

Owner complaints 2026-11-07: console children (nvidia-smi, tasklist,
powershell, node, ffmpeg) painted Windows Terminal tabs on a box where Windows
Terminal is the default terminal host. ``CREATE_NO_WINDOW`` alone still
allocates a console there, so the child also needs a ``STARTUPINFO`` with
``STARTF_USESHOWWINDOW`` + ``SW_HIDE``.

This file guards both halves: the helper really produces those flags, and no
module under backend/services or backend/routers spawns one of the known
console programs through bare ``subprocess``.
"""

from __future__ import annotations

import ast
import subprocess
import sys
from pathlib import Path

import pytest

BACKEND = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(BACKEND))

from services import hidden_spawn  # noqa: E402

CREATE_NO_WINDOW = 0x08000000
CONSOLE_PROGRAMS = {"tasklist", "taskkill", "powershell", "nvidia-smi", "node", "esbuild"}

win_only = pytest.mark.skipif(
    sys.platform != "win32", reason="console windows exist only on Windows"
)


@win_only
def test_kwargs_carry_the_hidden_flags():
    kw = hidden_spawn.no_window_kwargs()
    assert kw["creationflags"] & CREATE_NO_WINDOW
    info = kw["startupinfo"]
    assert info.dwFlags & subprocess.STARTF_USESHOWWINDOW
    assert info.wShowWindow == subprocess.SW_HIDE == 0


@win_only
def test_caller_creationflags_are_or_ed_not_replaced():
    kw = hidden_spawn.no_window_kwargs(creationflags=subprocess.CREATE_NEW_PROCESS_GROUP)
    assert kw["creationflags"] == (CREATE_NO_WINDOW | subprocess.CREATE_NEW_PROCESS_GROUP)


@win_only
def test_run_wrapper_injects_flags(monkeypatch):
    """Deterministic proof: the real kwargs reaching subprocess.run."""
    seen: dict = {}

    def fake_run(args, **kw):
        seen["args"] = args
        seen.update(kw)
        return "sentinel"

    monkeypatch.setattr(hidden_spawn.subprocess, "run", fake_run)
    assert hidden_spawn.run(["nvidia-smi", "-L"], capture_output=True) == "sentinel"
    assert seen["creationflags"] & CREATE_NO_WINDOW
    assert seen["startupinfo"].wShowWindow == 0
    assert seen["capture_output"] is True


def _spawn_calls(path: Path):
    """Yield (node, callee, first-arg-str) for subprocess-style spawn calls."""
    tree = ast.parse(path.read_text(encoding="utf-8", errors="replace"))
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        func = node.func
        if not isinstance(func, ast.Attribute):
            continue
        owner = func.value
        module = owner.id if isinstance(owner, ast.Name) else None
        if module not in {"subprocess", "sp"}:
            continue
        if func.attr not in {"run", "Popen", "call", "check_call", "check_output"}:
            continue
        first = node.args[0] if node.args else None
        program = None
        if (
            isinstance(first, ast.List)
            and first.elts
            and isinstance(first.elts[0], ast.Constant)
            and isinstance(first.elts[0].value, str)
        ):
            program = first.elts[0].value
        yield node, f"{module}.{func.attr}", program


def test_subprocess_fakes_accept_kwargs():
    """A fake of subprocess.run/Popen must swallow keyword arguments.

    ``hidden_spawn`` adds ``creationflags``/``startupinfo`` to every spawn, so a
    ``def fake_run(cmd, capture_output=False)`` patch raises TypeError the moment
    the helper changes its kwargs. Signature-level guard: any test function that
    looks like a spawn fake (name ``fake*``, first parameter ``cmd``/``args``/
    ``command``/``argv``) must declare ``**kwargs``.
    """
    spawn_first_params = {"cmd", "args", "command", "argv"}
    offenders = []
    for path in sorted((BACKEND / "tests").rglob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8", errors="replace"))
        for node in ast.walk(tree):
            if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                continue
            if not node.name.lstrip("_").startswith("fake"):
                continue
            params = node.args.args
            if not params or params[0].arg not in spawn_first_params:
                continue
            if node.args.kwarg is None:
                offenders.append(f"{path.relative_to(BACKEND)}:{node.lineno} {node.name}(...)")
    assert not offenders, (
        "test fakes of subprocess.run/Popen must accept **kwargs "
        "(def fake_run(cmd, *a, **kw)):\n" + "\n".join(offenders)
    )


def test_no_bare_console_spawn_in_backend():
    offenders = []
    for path in sorted(BACKEND.rglob("*.py")):
        if "tests" in path.relative_to(BACKEND).parts:
            continue
        for node, callee, program in _spawn_calls(path):
            if not program:
                continue
            name = Path(program).stem.lower()
            if name in CONSOLE_PROGRAMS:
                offenders.append(f"{path.relative_to(BACKEND)}:{node.lineno} {callee}({program!r})")
        tree = ast.parse(path.read_text(encoding="utf-8", errors="replace"))
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue
            func = node.func
            # os.system() runs the command through cmd.exe / sh -c with no way
            # to pass CREATE_NO_WINDOW, so it always risks painting a console.
            if (isinstance(func, ast.Attribute) and func.attr == "system"
                    and isinstance(func.value, ast.Name) and func.value.id == "os"):
                offenders.append(f"{path.relative_to(BACKEND)}:{node.lineno} os.system(...)")
    assert not offenders, (
        "console programs must be spawned through services.hidden_spawn "
        "(so they carry CREATE_NO_WINDOW + STARTF_USESHOWWINDOW); os.system() "
        "cannot carry the flags at all:\n"
        + "\n".join(offenders)
    )


def test_no_raw_subprocess_spawn_left_in_backend():
    """Every spawn in backend/ goes through services.hidden_spawn.

    A raw ``subprocess.run/Popen`` bypasses CREATE_NO_WINDOW + SW_HIDE and is
    one console allocation away from painting a terminal tab on the owner's
    screen. ``hidden_spawn`` itself is the only module allowed to call
    subprocess spawn functions directly.
    """
    offenders = []
    for path in sorted(BACKEND.rglob("*.py")):
        rel = path.relative_to(BACKEND)
        if "tests" in rel.parts or path.name == "hidden_spawn.py":
            continue
        for node, callee, program in _spawn_calls(path):
            # NOTHING is exempt here, not even a call that already passes
            # `creationflags`: that keyword is satisfied by any flag (the archive
            # worker used CREATE_NEW_PROCESS_GROUP alone, which hides nothing), so
            # accepting it would let the exact regression this test exists for walk
            # back in. The one legitimate caller is services.hidden_spawn itself.
            offenders.append(f"{rel}:{node.lineno} {callee}({program or '...'})")
    assert not offenders, (
        "use services.hidden_spawn.run/Popen/etc. instead of raw subprocess:\n"
        + "\n".join(offenders)
    )
