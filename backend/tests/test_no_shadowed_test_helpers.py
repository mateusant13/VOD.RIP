"""No test module may define the same top-level helper twice.

MEASURED 2026-11-09 (this repo): a test block appended to
`backend/tests/test_transcribe_fetch_resume.py` carried its own
`def _make_flac(path, seconds) -> None` while the module already had
`def _make_flac(path, seconds) -> Path`. The later definition silently REPLACED
the earlier one, so the two tests that existed before the change started calling
a helper that returns None:

    AttributeError: 'NoneType' object has no attribute 'read_bytes'
    AttributeError: 'NoneType' object has no attribute 'is_file'

Nothing in CI could see it: the file imports, the surviving helper is valid, and
the two RED tests looked like tests of the product. Python does not warn, and the
shadowed definition is gone from the namespace at run time — the AST is the only
place the collision is still visible.

This is a real invariant (a test module's helpers must mean one thing), so the
scan covers every test module in the directory rather than the one that broke.
"""
from __future__ import annotations

import ast
from pathlib import Path

TESTS = Path(__file__).resolve().parent


def _duplicate_top_level_names(source: str) -> list[str]:
    """Names (defs, classes, module constants) defined more than once at module level."""
    tree = ast.parse(source)
    seen: dict[str, int] = {}
    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            seen[node.name] = seen.get(node.name, 0) + 1
        elif isinstance(node, ast.Assign):
            for target in node.targets:
                if not isinstance(target, ast.Name):
                    continue
                # `fn = pytest.mark.real(fn)` re-binds the function it just
                # decorated - the marker idiom, not a shadow (426 modules scanned
                # 2026-11-09: this is the ONLY shape that legitimately repeats).
                if (
                    isinstance(node.value, ast.Call)
                    and node.value.args
                    and isinstance(node.value.args[0], ast.Name)
                    and node.value.args[0].id == target.id
                ):
                    continue
                seen[target.id] = seen.get(target.id, 0) + 1
    return sorted(name for name, count in seen.items() if count > 1)


def test_the_scanner_allows_the_marker_rebinding_idiom():
    """`fn = pytest.mark.real(fn)` is not a shadow — it must not be reported."""
    source = "def test_x():\n    pass\n\ntest_x = pytest.mark.real(test_x)\n"
    assert _duplicate_top_level_names(source) == []


def test_the_scanner_sees_a_shadowed_helper():
    """The negative arm: without it, a scanner that always returns [] passes."""
    source = "def helper():\n    return 1\n\ndef helper():\n    pass\n"
    assert _duplicate_top_level_names(source) == ["helper"]


def test_no_test_module_shadows_its_own_helpers():
    offenders: list[str] = []
    for path in sorted(TESTS.glob("test_*.py")):
        dups = _duplicate_top_level_names(path.read_text(encoding="utf-8"))
        # Reassigning a module constant on purpose is common; a duplicate NAME is
        # still a silent replacement, and the fix is a rename, so it is reported.
        if dups:
            offenders.append(f"{path.name}: {', '.join(dups)}")
    assert offenders == [], (
        "a top-level name is defined twice in these modules, so the later "
        "definition silently wins and every test using the earlier one changes "
        "meaning: " + " | ".join(offenders)
    )
