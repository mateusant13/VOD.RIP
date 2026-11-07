"""No tool in `scripts/` or `tools/` may start a console program un-hidden.

WHY THIS EXISTS
---------------
Owner complaint 2026-11-07, twice in one hour. The measured row:

    powershell.exe(41064) -> WindowsForms10.Window.20808 + SysShadow, 2.34 s, popup=True
    cmdline: powershell.exe -STA -NoProfile -ExecutionPolicy Bypass -File tools\\tray.ps1
    parent:  pythonw.exe(41000)  ->  "pythonw.exe tools\\sem-janela.py -- ... powershell ..."
    cadence: 3 pops in 60 minutes, ~2792 s apart

Both `tools/sem-janela.py` and `tools/tray.ps1` have since been deleted from this tree, but
that process was **8 hours old** and kept relaunching them from its own copy — the machine
still painted a window on the owner's screen from a feature that no longer exists. That is
the argument for a mechanical rule rather than a habit: a spawn site you deleted cannot be
audited, and a process you forgot cannot be stopped by reading today's source.

The backend half of this invariant is `backend/tests/test_hidden_spawn.py` (absolute: no raw
`subprocess` spawn at all). This file is the other half — the tools — plus the two Windows
shapes that keep slipping through the Python one:

  * `powershell`/`cmd` as a *script host* (`-File x.ps1`, `/c ...`): itself a console image,
    so `-WindowStyle Hidden` is applied only after the console exists and cannot prevent it;
  * `os.system(...)`: always `cmd /c`, cannot carry a flag.

Every legitimate call goes through `scripts/lib/hidden_exec.py` (Python),
`scripts/lib/hidden-exec.mjs` (Node) or `Invoke-HiddenNative`/`HiddenProcess.ps1`
(PowerShell).
"""

from __future__ import annotations

import ast
import shutil
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
HIDDEN_PY = ROOT / "scripts" / "lib" / "hidden_exec.py"

# Programs whose start allocates a console window when the parent has none.
CONSOLE_PROGRAMS = {
    "cmd",
    "powershell",
    "pwsh",
    "nvidia-smi",
    "tasklist",
    "taskkill",
    "node",
    "npm",
    "where",
    "ffmpeg",
    "ffprobe",
    "yt-dlp",
    "py",
    "python",
}

SPAWN_ATTRS = {"run", "Popen", "call", "check_call", "check_output"}


def _py_files() -> list[Path]:
    out: list[Path] = []
    for sub in ("scripts", "tools"):
        base = ROOT / sub
        if not base.exists():
            continue
        out.extend(p for p in sorted(base.rglob("*.py")) if "__pycache__" not in p.parts)
    return out


def _module_alias(tree: ast.AST) -> tuple[set[str], set[str]]:
    """(names bound to the `subprocess` MODULE, names imported FROM it).

    Both halves matter: `subprocess.run(...)` and `from subprocess import run` are the
    same spawn, while a bare `run(...)` that came from anywhere else is not.
    """
    modules = {"subprocess"}
    direct: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for a in node.names:
                if a.name == "subprocess":
                    modules.add(a.asname or "subprocess")
        elif isinstance(node, ast.ImportFrom) and node.module == "subprocess":
            for a in node.names:
                if a.name in SPAWN_ATTRS:
                    direct.add(a.asname or a.name)
    return modules, direct


def _program_name(node: ast.AST) -> str | None:
    if isinstance(node, (ast.List, ast.Tuple)) and node.elts:
        first = node.elts[0]
        if isinstance(first, ast.Constant) and isinstance(first.value, str):
            return first.value
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value  # shell string for os.system / subprocess with shell=True
    return None


def find_unhidden_spawns(path: Path) -> list[str]:
    tree = ast.parse(path.read_text(encoding="utf-8", errors="replace"))
    aliases, direct = _module_alias(tree)
    try:
        rel = path.relative_to(ROOT).as_posix()
    except ValueError:  # a temp file from the negative control
        rel = path.name
    found: list[str] = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        func = node.func
        target = None
        if isinstance(func, ast.Attribute) and isinstance(func.value, ast.Name):
            if func.value.id in aliases and func.attr in SPAWN_ATTRS:
                target = f"{func.value.id}.{func.attr}"
            elif func.attr == "system" and func.value.id == "os":
                found.append(f"{rel}:{node.lineno} os.system(...) — always cmd /c")
                continue
        elif isinstance(func, ast.Name) and func.id in direct:
            target = func.id  # `from subprocess import run`
        if target is None:
            continue
        args = list(node.args) + [k.value for k in node.keywords if k.arg == "args"]
        programs = [p for p in (_program_name(a) for a in args) if p]
        console = [p for p in programs if Path(str(p).split()[0]).stem.lower() in CONSOLE_PROGRAMS]
        if console:
            found.append(f"{rel}:{node.lineno} {target}({console[0]!r})")
    return found


def test_no_tool_spawns_a_console_program_directly():
    offenders: list[str] = []
    for path in _py_files():
        if path == HIDDEN_PY:
            continue
        offenders.extend(find_unhidden_spawns(path))
    assert not offenders, (
        "use scripts/lib/hidden_exec.py (run/popen/check_output) — a raw spawn of a console\n"
        "program paints a window on the owner's desktop:\n" + "\n".join(offenders)
    )


def test_the_detector_is_not_vacuous(tmp_path: Path):
    """Negative control: the scan must fire on the shape it exists for."""
    bad = tmp_path / "bad.py"
    bad.write_text(
        "import subprocess\n"
        "import os\n"
        "subprocess.run(['powershell', '-File', 'x.ps1'], creationflags=0x08000000)\n"
        "os.system('taskkill /PID 1 /F')\n",
        encoding="utf-8",
    )
    hits = find_unhidden_spawns(bad)
    assert any("powershell" in h for h in hits), "a raw powershell spawn must be reported"
    assert any("os.system" in h for h in hits), "os.system must be reported"

    good = tmp_path / "good.py"
    good.write_text(
        "from hidden_exec import run\nrun(['powershell', '-NoProfile', '-Command', 'x'])\n",
        encoding="utf-8",
    )
    assert find_unhidden_spawns(good) == [], "the hidden wrapper must be accepted"


def test_this_machine_has_no_console_power_shell_launcher_left():
    """`-File <script>.ps1` under a console-less parent is exactly what painted."""
    hits: list[str] = []
    for base in ("scripts", "tools", "backend"):
        root = ROOT / base
        if not root.exists():
            continue
        for path in root.rglob("*"):
            # Only the languages where a spawn is explicit. In a .ps1, `& powershell
            # -File x.ps1` runs INSIDE the current host and allocates nothing; the
            # .ps1 hits this scan first produced were help text and in-process calls.
            if path.suffix.lower() not in {".py", ".mjs"}:
                continue
            if "tests" in path.parts or path == Path(__file__).resolve():
                continue  # the scan's own text is not a spawn
            text = path.read_text(encoding="utf-8", errors="replace")
            for lineno, line in enumerate(text.splitlines(), 1):
                stripped = line.strip()
                if stripped.startswith("#") or stripped.startswith("'") or stripped.startswith("//"):
                    continue
                if "powershell" in line and "-File" in line and any(
                    spawn in line for spawn in ("subprocess", "Popen", "spawn", "exec", "run(")
                ):
                    if "hidden" in line.lower() or "Invoke-HiddenNative" in line:
                        continue
                    hits.append(f"{path.relative_to(ROOT).as_posix()}:{lineno}")
    assert not hits, (
        "a `powershell -File` launch must go through a hidden launcher "
        "(wscript/GUI host or hidden_exec):\n" + "\n".join(hits)
    )


if __name__ == "__main__":
    rc = subprocess.run([sys.executable, "-m", "pytest", str(Path(__file__)), "-q"]).returncode
    raise SystemExit(rc)
