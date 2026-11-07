"""No file in this tree may create a top-level window at runtime.

WHY THIS EXISTS
---------------
Owner complaint 2026-11-07, verbatim: "to vendo terminal dar pop up, DE NOVO, na
minha tela". The row that did it:

    powershell.exe(52420)  WindowsForms10.Window.8.app...  lifetime 1.14 s  popup=True
    cmdline: powershell -NoProfile -Sta -Command Add-Type -AssemblyName
             System.Windows.Forms; $f = New-Object System.Windows.Forms.Form;
             $f.Text='vodrip-pops-positive-control'; $f.Opacity=0.01;
             $f.Location=(-3000,-3000); $f.Show(); ...
    cwd: this repo.  chain: powershell <- python <- bun <- omp <- pwsh

A lane proved its window sensor alive by showing a form for 1.2 s. "Invisible" was
wrong twice: the sensor classifies by the window object (popup=True,
terminal_flash, 1.14 s lifetime), and Windows composites a frame for an
Opacity-0.01 form wherever it sits. That command was an eval cell, so no file grep
could have caught it — but any SCRIPTED recurrence is caught here, which is the
half a lane can no longer get wrong by forgetting.

The console half already has its guards: `backend/tests/test_no_console_children.py`
(scripts/ + tools/, with `os.system` and `-WindowStyle Hidden` traps) and
`backend/tests/test_hidden_spawn.py` (backend/, absolute: no raw subprocess spawn).

Deliberately NOT matched here: `ShowWindow`, `os.startfile`, `shell.open`,
`BrowserWindow`, `MessageBox` in product code — those are either the app showing
ITS window, a URL the user asked to open, or the installer. This guard is about a
window nobody asked for, which is what a diagnostic, a probe or a lane creates.
"""

from __future__ import annotations

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]

SKIP_DIRS = {
    "node_modules", ".git", "dist", "build", "release", "__pycache__",
    ".pytest_cache", ".npm-cache", "test-results", "vendor", ".cache", "tmp",
    ".agent-work", ".scout", ".codeintel", ".bend-ledger",
}
SCAN_SUFFIXES = {".py", ".ps1", ".cmd", ".bat", ".mjs", ".js", ".cjs", ".ts", ".tsx"}

WINDOW_CREATION = [
    (re.compile(r"System\.Windows\.Forms\.Form", re.I), "a WinForms Form"),
    (re.compile(r"\bNew-Object\s+System\.Windows\.Forms", re.I), "a WinForms object"),
    (re.compile(r"\bStart-Process\b(?![^\n]*-WindowStyle\s+Hidden)", re.I), "Start-Process without -WindowStyle Hidden"),
]

# Every entry MUST name why the window IS the product, not a diagnostic.
ALLOWED: dict[str, str] = {
    "backend/scripts/cookie_extension_auto_install.ps1":
        "drives the extension-install UI the owner asked for; its Start-Process launches the "
        "installer and the browser profile it must watch",
    "backend/scripts/manual_extension_manager_tab.ps1":
        "the manual extension manager tab, opened on purpose by a person",
}

# Files whose STRINGS are the patterns themselves.
SELF_EVIDENT = {
    "tests/test_no_window_creation.py",
    "backend/tests/test_no_console_children.py",
}


def _files() -> list[Path]:
    out: list[Path] = []
    for p in ROOT.rglob("*"):
        if not p.is_file() or p.suffix.lower() not in SCAN_SUFFIXES:
            continue
        if any(part in SKIP_DIRS for part in p.parts):
            continue
        out.append(p)
    return sorted(out)


def _hits(text: str) -> list[str]:
    """Matches in CODE lines only, reported with the file's own line numbers."""
    found: list[str] = []
    for lineno, line in enumerate(text.splitlines(), 1):
        stripped = line.lstrip()
        if stripped.startswith(("#", "//", "*")):
            continue
        for pattern, what in WINDOW_CREATION:
            if pattern.search(line):
                found.append(f"{what} (line {lineno})")
    return found


def test_no_script_creates_a_window_outside_the_allowlist():
    offenders: list[str] = []
    for path in _files():
        rel = path.relative_to(ROOT).as_posix()
        if rel in ALLOWED or rel in SELF_EVIDENT:
            continue
        try:
            text = path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        hits = _hits(text)
        if hits:
            offenders.append(f"{rel}: {', '.join(sorted(set(hits)))}")
    assert not offenders, "a file creates a window at runtime:\n  " + "\n  ".join(offenders)


def test_the_allowlist_has_no_stale_entries():
    stale = [rel for rel in ALLOWED if not (ROOT / rel).exists()]
    assert not stale, f"ALLOWED names files that no longer exist: {stale}"


def test_the_scan_sees_the_reported_command():
    """Non-vacuity control: the exact incident shape must be detected."""
    reported = (
        "Add-Type -AssemblyName System.Windows.Forms\n"
        "$f = New-Object System.Windows.Forms.Form\n"
        "$f.Opacity = 0.01\n$f.Show()\n"
    )
    hits = _hits(reported)
    assert hits, "the scan did not see the reported window-creation command"
    assert any("WinForms" in h for h in hits), hits


def test_the_scan_ignores_prose_that_names_the_rule():
    prose = "# never do: New-Object System.Windows.Forms.Form -- see AGENTS.md\n"
    assert _hits(prose) == []
