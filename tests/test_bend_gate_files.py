"""The Bend gate must be RUNNABLE from this worktree, not only from the index.

MEASURED 2026-11-09: `wsl -d ubuntu-bend -- bash tools/bend_verify.sh` failed with
`syntax error near unexpected token '{\r'` because the worktree copy of the script
had CRLF endings, while `git ls-files --eol` reported `i/lf w/crlf attr/text eol=lf`
— the attribute was correct and nothing read the worktree. `git checkout -- <file>`
does NOT repair it (the file has no diff, so git writes nothing); the repair is
delete + checkout.

A gate that cannot run is worse than a red gate: it silently stops checking 30 laws
and 8 negative controls. These arms are cheap and they fail on the exact rewrite.
"""
from __future__ import annotations

from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def test_the_bend_gate_script_has_lf_endings():
    script = ROOT / "tools" / "bend_verify.sh"
    assert script.is_file(), script
    raw = script.read_bytes()
    assert b"\r\n" not in raw, (
        "tools/bend_verify.sh has CRLF in the worktree: bash inside ubuntu-bend "
        "refuses it. Repair: rm + `git checkout -- tools/bend_verify.sh`."
    )
    assert raw.startswith(b"#!/usr/bin/env bash"), raw[:40]


def test_the_bend_sources_have_lf_endings():
    offenders = [
        p.name
        for p in sorted((ROOT / "bend_core").glob("*.bend"))
        if b"\r\n" in p.read_bytes()
    ]
    assert not offenders, f"CRLF in bend_core: {offenders}"
