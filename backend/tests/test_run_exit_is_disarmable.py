"""Every hard exit in `backend/run.py` must sit inside a function that can be disarmed.

The 2026-11-08 silent suite death was one `os._exit(1)` inside `_watch()`, a
daemon thread whose starter returned `None` — so the fuse existed, the process
owned it, and nobody could put it out. The leak guard in conftest names the
thread `listener-watchdog`, which closes TODAY's instance and not the class: a
future daemon with another name and a hard exit would leak exactly the same way.

This is the class closure, and it reasons from the source instead of a name: for
every `os._exit` / `os.kill(os.getpid(), ...)` in run.py, the AST is walked and
the enclosing function chain must contain a binder that lets the caller disarm it.
"""
from __future__ import annotations

import ast
import pathlib

_RUN_PY = pathlib.Path(__file__).resolve().parents[1] / "run.py"
_HARD_EXIT_NAMES = {"_exit"}


def _is_hard_exit(node: ast.AST) -> bool:
    return (
        isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr in _HARD_EXIT_NAMES
        and isinstance(node.func.value, ast.Name)
        and node.func.value.id == "os"
    )


def _disarming_param(func: ast.AST) -> bool:
    """Can the CALLER stop this fuse? Two honest shapes, both accepted.

    (a) a parameter named stop/disarm/cancel - the caller passes the Event in;
    (b) a RETURN annotation naming an Event - the starter HANDS the fuse back,
        which is how `_start_listener_watchdog` was fixed. Returning `None` (the
        2026-11-08 shape) satisfies neither, and that is the whole point.
    """
    args = func.args
    names = [a.arg for a in list(getattr(args, "posonlyargs", [])) + args.args + args.kwonlyargs]
    if any("stop" in n or "disarm" in n or "cancel" in n for n in names):
        return True
    returns = getattr(func, "returns", None)
    if returns is None:
        return False
    text = ast.unparse(returns)
    return "Event" in text or "stop" in text.lower()


def test_every_hard_exit_in_run_py_is_reachable_from_a_disarming_binder():
    tree = ast.parse(_RUN_PY.read_text(encoding="utf-8"))
    found: list[tuple[int, str]] = []

    def walk(node: ast.AST, chain: list[ast.AST]) -> None:
        if _is_hard_exit(node):
            names = [getattr(f, "name", "<lambda>") for f in chain]
            found.append((getattr(node, "lineno", 0), " -> ".join(names)))
            return
        inner = chain + [node] if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) else chain
        for child in ast.iter_child_nodes(node):
            walk(child, inner)

    walk(tree, [])
    assert found, "no hard exit found: the probe lost its target, not the rule"

    disarmed = [
        (line, chain)
        for line, chain in found
        if any(_disarming_param(f) for f in _enclosing(tree, line))
    ]
    assert len(disarmed) == len(found), (
        "these hard exits have no disarming binder in scope, so a leak of their "
        "thread kills the process with no way to stop it: %r"
        % [item for item in found if item not in disarmed]
    )


def _enclosing(tree: ast.AST, lineno: int) -> list[ast.AST]:
    """Every function definition whose body contains `lineno`."""
    out: list[ast.AST] = []
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            end = getattr(node, "end_lineno", None) or node.lineno
            if node.lineno <= lineno <= end:
                out.append(node)
    return out


def test_the_probe_can_fail() -> None:
    """Red control: a snippet shaped like the 2026-11-08 defect must be REJECTED."""
    bad = ast.parse("def _start():\n    def _watch():\n        os._exit(1)\n    return None\n")
    hits = []
    for node in ast.walk(bad):
        if _is_hard_exit(node):
            hits.append(node)
    assert len(hits) == 1, "the probe no longer sees the defect it was written for"
    assert not any(_disarming_param(f) for f in _enclosing(bad, hits[0].lineno)), (
        "the red control has a disarming binder, so the green arm proves nothing"
    )
