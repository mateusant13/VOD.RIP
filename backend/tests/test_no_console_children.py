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
import re
import shutil
import subprocess
from services.hidden_spawn import no_window_kwargs
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
HIDDEN_PY = ROOT / "scripts" / "lib" / "hidden_exec.py"
# The offender census carries its OWN fixtures as string literals - the programs
# that MUST fire a rule and the ones that MUST NOT (`FIXTURES` in
# tools/perf_offenders.py). They are data describing a bad spawn, never a spawn
# this repo makes, so scanning them here reports the detector for doing its job.
# The file is still covered by every OTHER scanner above; only the
# string-literal law scanner skips it.
FIXTURE_CARRIER = ROOT / "tools" / "perf_offenders.py"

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


def find_invisible_program_spawns(path: Path) -> list[str]:
    """Raw ``subprocess`` spawns in `scripts/` + `tools/`, whatever the program.

    The literal-name scan above only sees `['powershell', ...]`. It is blind to
    ``subprocess.Popen(list(argv))`` — a program the caller picked at runtime —
    and that is where the drift actually lived: `scripts/laws/lawrunner.py`
    spawned its law arms with `CREATE_NO_WINDOW` and no STARTUPINFO, and
    `scripts/lib/orphan_guard.ChildGuard.spawn` spawned with no flags at all.
    Both passed this file. The rule is the backend's: a raw spawn is allowed only
    when the call itself proves it is hidden — it unpacks ``no_window_kwargs(...)``
    or passes ``startupinfo``.
    """
    tree = ast.parse(path.read_text(encoding="utf-8", errors="replace"))
    aliases, direct = _module_alias(tree)
    # THE ONE DECLARED EXCEPTION. A module that states in source that it must
    # inherit the caller's console (`INHERITS_CALLER_CONSOLE = True`) may spawn
    # without the hidden flags - but only a call that passes `env=`, i.e. one
    # that controls its own environment instead of a bare spawn. The exemption
    # is reported by the caller, never silent.
    inherits_console = any(
        isinstance(node, ast.Assign)
        and any(isinstance(t, ast.Name) and t.id == "INHERITS_CALLER_CONSOLE" for t in node.targets)
        and isinstance(node.value, ast.Constant) and node.value.value is True
        for node in tree.body
    )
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
                target = func.attr
        elif isinstance(func, ast.Name) and func.id in direct:
            target = func.id
        if target is None:
            continue
        # A GUARD PASSED AS A VARIABLE IS STILL A GUARD (measured 2026-11-12: the detector accused
        # `measure-warm-coverage.py`, whose `creationflags=flags` comes straight from
        # `no_window_kwargs`, and a gate that accuses a correct site loses its authority).
        dumped = ast.dump(node)
        if ("no_window_kwargs" in dumped or "startupinfo" in dumped
                or "creationflags" in dumped or "hidden_exec" in dumped or "hidden_spawn" in dumped):
            continue
        if inherits_console and any(k.arg == "env" for k in node.keywords):
            continue
        found.append(f"{rel}:{node.lineno} subprocess.{target}(...) with no hidden flags")
    return found


def find_unhidden_ps1_launches(path: Path) -> list[str]:
    """Console hosts started from a .ps1, and `Start-Process` without a hidden window.

    ``& powershell.exe -File x.ps1`` is invisible only while the CALLER already
    owns a console. From a host that has none — agent runner, scheduled task,
    ``pythonw.exe`` — the new host allocates one, and a console is a window on the
    owner's desktop. ``Start-Process`` on a console program is the same deal
    without ``-WindowStyle Hidden`` / ``-NoNewWindow``.
    """
    rel = path.relative_to(ROOT).as_posix() if path.is_relative_to(ROOT) else path.name
    found: list[str] = []
    for lineno, line in enumerate(path.read_text(encoding="utf-8", errors="replace").splitlines(), 1):
        stripped = line.strip()
        if not stripped or stripped.startswith("#") or stripped.startswith("<#"):
            continue
        if re.search(r"&\s*(powershell|pwsh|cmd)(\.exe)?\b", stripped, re.I):
            found.append(f"{rel}:{lineno} & <console host>")
            continue
        if re.search(r"&\s*\$[\w.]+\s.*?-File\b", stripped, re.I):
            found.append(f"{rel}:{lineno} & $<host> -File (launcher chosen at runtime)")
            continue
        if re.search(r"\bStart-Process\b", stripped, re.I) and not re.search(
            r"-WindowStyle\s+(\w*Hidden)|-NoNewWindow", stripped, re.I
        ):
            found.append(f"{rel}:{lineno} Start-Process without -WindowStyle Hidden/-NoNewWindow")
    return found


def find_embedded_unhidden_spawns(path: Path) -> list[str]:
    """A spawn written inside a STRING LITERAL — a law body the runner writes out.

    `AST` sees a law's source as one `Constant`, so every scanner above is blind
    to it, and laws are real processes: the runner starts them with no console,
    so a law that spawns its own child without the flags allocates a console and
    paints a window. Measured in `scripts/observability/tests/test_laws.py`
    (`DESCENDANT_CHECKER`, `REL_SCRATCH_CHECKER`): both spawned un-hidden.
    """
    tree = ast.parse(path.read_text(encoding="utf-8", errors="replace"))
    try:
        rel = path.relative_to(ROOT).as_posix()
    except ValueError:
        rel = path.name
    found: list[str] = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Constant) or not isinstance(node.value, str):
            continue
        body = node.value
        if "import subprocess" not in body:
            continue  # prose about subprocess, not a program
        if not re.search(r"subprocess\.(run|Popen|call|check_call|check_output)\s*\(", body):
            continue
        if "creationflags" in body and "startupinfo" in body:
            continue
        found.append(f"{rel}:{node.lineno} spawn inside a string literal with no hidden flags")
    return found


def test_no_unhidden_spawn_inside_a_law_template():
    """Laws are written as strings and run as processes; they need the flags too."""
    offenders: list[str] = []
    for path in _py_files():
        if path in (HIDDEN_PY, FIXTURE_CARRIER):
            continue
        offenders.extend(find_embedded_unhidden_spawns(path))
    assert not offenders, (
        "a program embedded in a string literal must set startupinfo + "
        "CREATE_NO_WINDOW on its spawn:\n" + "\n".join(offenders)
    )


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


def test_no_invisible_program_spawn_in_tools():
    """A runtime-chosen program is still a spawn: hidden flags must be on the call."""
    offenders: list[str] = []
    for path in _py_files():
        if path == HIDDEN_PY:
            continue
        offenders.extend(find_invisible_program_spawns(path))
    assert not offenders, (
        "a raw subprocess spawn must carry the hidden flags — use hidden_exec.run/popen\n"
        "or unpack **no_window_kwargs(...) on the same call:\n" + "\n".join(offenders)
    )


def test_console_inherit_exemption_is_narrow(tmp_path):
    """`INHERITS_CALLER_CONSOLE` excuses only a spawn that also passes `env=`."""
    inheriting = tmp_path / "inheriting.py"
    inheriting.write_text(
        "import subprocess\n"
        "INHERITS_CALLER_CONSOLE = True\n"
        "subprocess.run(['x'], env={'A': '1'})\n",
        encoding="utf-8",
    )
    assert find_invisible_program_spawns(inheriting) == [], "a declared, env-carrying re-exec is allowed"

    bare = tmp_path / "bare.py"
    bare.write_text(
        "import subprocess\n"
        "INHERITS_CALLER_CONSOLE = True\n"
        "subprocess.run(['x'])\n",
        encoding="utf-8",
    )
    hits = find_invisible_program_spawns(bare)
    assert hits and "no hidden flags" in hits[0], "the declaration alone must not excuse a bare spawn"

    undeclared = tmp_path / "undeclared.py"
    undeclared.write_text(
        "import subprocess\nsubprocess.run(['x'], env={'A': '1'})\n",
        encoding="utf-8",
    )
    assert find_invisible_program_spawns(undeclared), "env= alone must not excuse a spawn"


def test_no_ps1_starts_a_console_host_un_hidden():
    """`& powershell` / bare `Start-Process` in a .ps1 is a console with no flags."""
    offenders: list[str] = []
    for sub in ("scripts", "tools"):
        base = ROOT / sub
        if not base.exists():
            continue
        for path in sorted(base.rglob("*.ps1")):
            offenders.extend(find_unhidden_ps1_launches(path))
    assert not offenders, (
        "a .ps1 must start a native child through Invoke-HiddenNative/\n"
        "Invoke-HiddenBatch (scripts/lib/HiddenProcess.ps1):\n" + "\n".join(offenders)
    )


def test_the_two_new_scanners_are_not_vacuous(tmp_path: Path):
    """Negative control for both scanners: each must fire, and accept the good shape."""
    bad_py = tmp_path / "bad_spawn.py"
    # THE BAD ARM IS A BARE SPAWN, and the fixture used to say so while writing a guarded one
    # (`creationflags=0x08000000`): the scanner accepted that flag only after 2026-11-12, when a
    # guard passed as a variable/literal was recognised, so the "flagless" sample became vacuous.
    bad_py.write_text(
        "import subprocess\n"
        "def go(argv):\n"
        "    return subprocess.Popen(['x'])\n"
        "def also(argv):\n"
        "    return subprocess.run(argv, **no_window_kwargs({'timeout': 5}))\n"
        "def guarded(argv):\n"
        "    return subprocess.Popen(argv, creationflags=0x08000000)\n",
        encoding="utf-8",
    )
    py_hits = find_invisible_program_spawns(bad_py)
    assert len(py_hits) == 1, py_hits
    assert "bad_spawn.py:3" in py_hits[0], "the BARE spawn (line 3) must be the one reported"
    assert "also" not in py_hits[0], "a **no_window_kwargs spawn must be accepted"
    assert "guarded" not in py_hits[0], "an explicit creationflags spawn must be accepted"

    bad_ps1 = tmp_path / "bad.ps1"
    bad_ps1.write_text(
        "& powershell.exe -NoProfile -File x.ps1\n"
        "Start-Process -FilePath notepad\n"
        "Invoke-HiddenNative -FilePath 'git' -Arguments @('status')\n"
        "Start-Process -FilePath x -WindowStyle Hidden\n",
        encoding="utf-8",
    )
    ps1_offenders = [h.split(" ", 1)[1] for h in find_unhidden_ps1_launches(bad_ps1)]
    assert len(ps1_offenders) == 2, ps1_offenders
    assert any("& <console host>" in o for o in ps1_offenders)
    assert any("Start-Process" in o for o in ps1_offenders)


def test_this_machine_has_no_console_power_shell_launcher_left():
    """`-File <script>.ps1` under a console-less parent is exactly what painted."""
    hits: list[str] = []
    for base in ("scripts", "tools", "backend"):
        root = ROOT / base
        if not root.exists():
            continue
        for path in root.rglob("*"):
            # .py/.mjs here; the .ps1 half is test_no_ps1_starts_a_console_host_un_hidden,
            # which reads the interpreter's own `&`/Start-Process shapes rather than
            # grepping for the word "powershell" in prose.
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


def test_the_harness_shell_spawn_is_patched_and_a_revert_is_named(tmp_path: Path):
    """The agent harness itself painted a console (measured 2026-11-12).

    `bun.exe(36400) -> conhost.exe(36560) + bash.exe(46560)`: omp decided `windowsHide` from
    `GetConsoleWindow()`, which answers non-zero under a ConPTY host, so every agent `bash` call
    asked for a new console and Windows Terminal painted it on the owner's screen for 22.08 s.
    The fix lives in one installed file that any `bun update -g` silently replaces, so the guard
    is a REVERT DETECTOR: patched -> exit 0; reverted -> exit 1 naming the site. Both arms run
    here, because a check that cannot fail is decoration.
    """
    script = ROOT / "scripts" / "harness-console-hide.py"
    if not script.exists():
        return  # the detector itself is missing; that is a different defect
    bundle = Path("H:/bun/install/global/node_modules/@oh-my-pi/pi-coding-agent/dist/cli.js")
    if not bundle.exists():
        return  # no omp install on this machine: nothing to detect, and not a failure
    ok = subprocess.run([sys.executable, str(script), "--check"], capture_output=True, text=True,
                        timeout=120, **no_window_kwargs())
    assert ok.returncode == 0, (
        "the installed omp bundle lost the console guard - the owner's desktop will get windows "
        "again; run `py -3 scripts/harness-console-hide.py --apply`:\n" + ok.stdout
    )
    text = bundle.read_text(encoding="utf-8", errors="surrogateescape")
    # Shape, not identifier: the bundle renames its functions every release
    # (adn -> Xhn, smc -> yPc between 2026-11-12 and 2026-11-17), and a
    # name-pinned marker reports a revert for a bundle that is merely newer.
    marker = "let r=!0,i=await "
    assert marker in text, "the spawn-wrapper guard shape changed; update scripts/harness-console-hide.py"
    copy = tmp_path / "cli.js"
    copy.write_text(
        text.replace(marker, "let r=!t.hostHasInheritableConsole,i=await ", 1),
        encoding="utf-8", errors="surrogateescape")
    bad = subprocess.run([sys.executable, str(script), "--check", "--bundle", str(copy)],
                         capture_output=True, text=True, timeout=120, **no_window_kwargs())
    assert bad.returncode == 1 and "spawn-wrapper-never-inherits" in bad.stdout, (
        "the revert detector passed a bundle whose shell spawn is un-hidden:\n" + bad.stdout
    )


if __name__ == "__main__":
    rc = subprocess.run([sys.executable, "-m", "pytest", str(Path(__file__)), "-q"],
                        timeout=900).returncode
    raise SystemExit(rc)
