"""The bot-gate freeze must be liftable from production code.

Measured 2026-10-12: clear_youtube_gate() described itself as the "tests /
operator escape hatch" (services/yt_gate.py:154) and had TEST-ONLY callers.
The freeze is process-wide, longest-wins, and stops the archive worker and
channel previews for up to 30 minutes, so a wrong arm was also a
self-extending one that nothing could lift.
"""
import ast
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from services import yt_gate  # noqa: E402


def test_an_armed_freeze_is_actually_lifted():
    yt_gate.clear_youtube_gate()
    yt_gate.note_youtube_gate("unit test arm", freeze_sec=600)
    assert yt_gate.youtube_gate_active() is True
    yt_gate.clear_youtube_gate()
    assert yt_gate.youtube_gate_active() is False
    assert yt_gate.gate_remaining_sec() == 0.0


def _production_calls_of(name: str) -> list[str]:
    """Every production file that CALLS `name`, found by AST, not by substring.

    The previous arm grepped for `"clear_youtube_gate(" in text`, which matches
    the `def clear_youtube_gate() -> None:` line itself in services/yt_gate.py.
    The arm therefore passed with zero callers and could not fail: the exact
    red it was written for (a freeze nothing can lift) was invisible to it.
    `ast.Call` + `_call_name` sees a call expression and nothing else.
    """
    root = Path(__file__).resolve().parents[1]
    found: list[str] = []
    for path in root.rglob("*.py"):
        rel = path.relative_to(root)
        if "tests" in rel.parts or "node_modules" in rel.parts:
            continue
        try:
            tree = ast.parse(path.read_bytes())
        except (OSError, SyntaxError, ValueError):
            continue
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue
            func = node.func
            callee = func.id if isinstance(func, ast.Name) else (
                func.attr if isinstance(func, ast.Attribute) else None
            )
            if callee == name:
                found.append(f"{rel.as_posix()}:{node.lineno}")
                break
    return found


def test_the_escape_hatch_has_a_non_test_caller():
    """RED before this change: every caller of clear_youtube_gate was a test."""
    callers = _production_calls_of("clear_youtube_gate")
    assert callers, (
        "clear_youtube_gate has no production caller again - the freeze is "
        "unliftable"
    )


def test_the_preview_session_is_the_caller_that_lifts_the_freeze():
    """Pin the load-bearing caller, not just "some caller exists".

    services/preview/session.py lifts the freeze when a preview succeeds
    without a bot-gate answer; that is the path that ends the 30-minute
    process-wide stop. An arm that only demands A caller would go green the day
    an incidental import-time call appears while the real recovery path rots.
    """
    callers = _production_calls_of("clear_youtube_gate")
    assert any(c.startswith("services/preview/session.py:") for c in callers), (
        f"the preview recovery path no longer lifts the bot-gate freeze; "
        f"production callers are {callers}"
    )
