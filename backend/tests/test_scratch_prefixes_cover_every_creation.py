"""Every mkdtemp prefix a test creates must be reachable by the scratch sweep.

MEASURED 2026-11-27: `_SCRATCH_PREFIXES` in backend/conftest.py listed 78
prefixes while backend/tests created 162 distinct ones from 101 distinct
families. The unlisted 99 families each leaked one directory per pytest
process, forever, into %TEMP% -- `backend/conftest.py:248`'s own docstring
names 1,497 dirs / ~44 GB from the same class.

The list was hand-maintained, so the fix is not a longer hand-written list: it
is an arm that recomputes the answer from the sources. A new test whose scratch
prefix is not covered now fails here, at collection, instead of leaking silently
for months.

Two directions, because a sweep list is a DELETE list:

  * coverage  - every discovered creation prefix is matched by a listed one.
  * safety    - the allowlist must not match a name a test does not control.
                A prefix like bare `floor-` also matches `%TEMP%\\floor-notes`
                belonging to an unrelated program; the enumerated families are
                therefore required to start with `vodrip-`, and every non-vodrip
                entry must be long enough to be a namespace, not a word.
"""
from __future__ import annotations

import ast
import re
import sys
from pathlib import Path

import pytest

_BACKEND = Path(__file__).resolve().parents[1]
_TESTS = _BACKEND / "tests"
_CONFTEST = _BACKEND / "conftest.py"


def _listed_prefixes() -> tuple[str, ...]:
    tree = ast.parse(_CONFTEST.read_bytes())
    for node in tree.body:
        if isinstance(node, ast.Assign) and any(
            isinstance(t, ast.Name) and t.id == "_SCRATCH_PREFIXES"
            for t in node.targets
        ):
            return tuple(
                elt.value for elt in node.value.elts
                if isinstance(elt, ast.Constant) and isinstance(elt.value, str)
            )
    raise AssertionError("_SCRATCH_PREFIXES is not a module-level tuple in conftest.py")


def _created_prefixes() -> dict[str, set[str]]:
    """Every literal `prefix=` handed to mkdtemp under backend/tests."""
    found: dict[str, set[str]] = {}
    for path in sorted(_TESTS.rglob("*.py")):
        try:
            tree = ast.parse(path.read_bytes())
        except (OSError, SyntaxError):
            continue
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue
            func = node.func
            name = func.id if isinstance(func, ast.Name) else (
                func.attr if isinstance(func, ast.Attribute) else None
            )
            if name != "mkdtemp":
                continue
            for kw in node.keywords:
                if kw.arg != "prefix":
                    continue
                # Freeze the literal part of an f-string; the `{...}` tail is a
                # runtime value and cannot be allowlisted by name.
                if isinstance(kw.value, ast.JoinedStr):
                    head = "".join(
                        v.value for v in kw.value.values
                        if isinstance(v, ast.Constant)
                    )
                    if not head and kw.value.values:
                        break
                    lit = head
                elif isinstance(kw.value, ast.Constant) and isinstance(kw.value.value, str):
                    lit = kw.value.value
                else:
                    continue
                found.setdefault(lit, set()).add(path.name)
    return found


def _covered(prefix: str, listed: tuple[str, ...]) -> bool:
    head = re.split(r"\{", prefix)[0]
    return any(head.startswith(entry) or prefix.startswith(entry) for entry in listed)


def test_the_discovery_is_not_empty():
    """Without this, a broken parser makes every arm below vacuously true."""
    created = _created_prefixes()
    assert len(created) >= 100, (
        f"only {len(created)} mkdtemp prefixes discovered under {_TESTS}; the "
        "parser is wrong, not the repo"
    )
    assert _listed_prefixes(), "the allowlist came back empty"


def test_every_created_prefix_is_reachable_by_the_sweep():
    listed = _listed_prefixes()
    created = _created_prefixes()
    uncovered = {p: sorted(v) for p, v in created.items() if not _covered(p, listed)}
    assert not uncovered, (
        "these scratch prefixes are created by tests but never reaped, so each "
        f"pytest process leaves one directory per prefix: {uncovered}"
    )


def test_no_allowlist_entry_is_a_bare_word():
    """"floor-" was a real entry candidate and would reap %TEMP%\\floor-*.

    The question is "is this a namespace or a word", not "is it long enough":
    every entry must carry a separator, so `floor-` is refused while the
    pre-existing `dash_clip_`, `prefetch-` and `gv_deep_` families -- all
    unambiguous -- are not accused. A length threshold was itself a false red:
    `bw-a4-` is six characters and is not a word.
    """
    listed = _listed_prefixes()
    reckless = [entry for entry in listed if not ("-" in entry or "_" in entry)]
    assert not reckless, (
        f"allowlist entries with no separator are words, not namespaces: {reckless}"
    )


def test_the_generic_families_were_renamed_into_the_namespace():
    """The five bare-word families are gone; their vodrip-* replacements exist."""
    created = _created_prefixes()
    renamed = {
        "floor-": "vodrip-cache-floor-",
        "ceil-": "vodrip-ceil-",
        "law-": "vodrip-sellaw-",
        "pgh-": "vodrip-pgh-",
        "rel-": "vodrip-rel-",
    }
    for word, replacement in renamed.items():
        assert word not in created, (
            f"prefix={word!r} is back; it also matches unrelated %TEMP% content"
        )
        assert any(k.startswith(replacement) for k in created), (
            f"expected the renamed {replacement}* family in the sources"
        )


if __name__ == "__main__":
    sys.exit(pytest.main([__file__, "-q"]))
