"""Keep the omp CLI from painting a console on the owner's desktop (measured 2026-11-12).

THE DEFECT. Every `bash` call an agent makes is spawned by omp, and omp decided `windowsHide` from
`kernel32!GetConsoleWindow()`: `adn()` -> `windowsHide: r`, `r = !hostHasInheritableConsole`. Under
herdr every omp's stdout is the pane's ConPTY, the probe answers "true", `windowsHide` becomes false,
and the child `bash.exe` asks the kernel for a console -- Windows allocates `conhost.exe` as a child of
bun and Windows Terminal paints it. Proven by the row `bun.exe(36400) -> conhost.exe(36560)` while all
11 pseudoconsole hosts on the box were children of `herdr.exe`.

WHY THIS SCRIPT EXISTS. The fix lives in ONE file (`dist/cli.js` of the installed package) that any
`bun update -g` / version bump silently replaces. A revert produces no error, no journal row -- the
window just comes back and the owner sees it before any instrument does. So:

    py -3 scripts/harness-console-hide.py --check    # exit 0 = patched, 1 = REVERTED (names which site)
    py -3 scripts/harness-console-hide.py --apply    # idempotent re-apply, then node --check

Four markers, each one a place where the wrong premise was used (the names are
the CLASS, because the bundle mangles its identifiers every release):
  spawn-wrapper-never-inherits  `let r=<anything>` -> `let r=!0`   (the shell spawn: every bash call)
  kernel-hide-always-true       always hide on win32               (python / ida children)
  module-init-hide-true         `windowsHide:!0`                   (module-init spawn flags)
  conpty-not-inheritable        a pseudoconsole is NOT an inheritable console
                                (GetClassNameW contains PseudoConsole)
"""
from __future__ import annotations

import argparse
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from lib import hidden_exec  # repo-local hidden launcher (no console window)

PKG = Path("H:/bun/install/global/node_modules/@oh-my-pi/pi-coding-agent/dist/cli.js")

# The marker names are the CLASS they guard, not the function name: the bundle
# mangles its identifiers every release (adn/ZSt/lFa/tmc in the 2026-11-12
# build, Xhn/nRt/l5a/pPc in the 2026-11-17 one), so a name-based marker reports
# MISS for a bundle that is merely newer.  Each entry accepts either shape.
MARKERS = {
    # A marker must match the PATCHED text only: an "either shape" pattern
    # reports OK for a bundle that was never patched (measured 2026-11-27 -
    # the apply printed OK while the spawn wrapper still read
    # `let r=t.hostHasInheritableConsole===void 0?!0:!t.hostHasInheritableConsole`).
    "spawn-wrapper-never-inherits": re.compile(
        r'function (?:adn|Xhn)\(e,t?\)\{.{0,300}?let r=!0,'
    ),
    "kernel-hide-always-true": re.compile(
        r'function (?:ZSt|nRt)\(e\)\{if\(e\.platform!=="win32"\)return!1;return!0\}'
    ),
    "module-init-hide-true": re.compile(r'return\{detached:!1,windowsHide:!0\}'),
    "conpty-not-inheritable": re.compile(r'PseudoConsole'),
}

PATCHES = [
    # (name, pattern, replacement)
    ("spawn-wrapper-never-inherits",
     re.compile(r'(function (?:adn|Xhn)\(e,t?\)\{.{0,300}?)'
                r'(?:let r=[^,;]+?,|let r=t\.hostHasInheritableConsole===void 0\?!0:!t\.hostHasInheritableConsole,)'),
     r'\1let r=!0,'),
    ("kernel-hide-always-true",
     re.compile(r'function (ZSt|nRt)\(e\)\{if\(e\.platform!=="win32"\)return!1;return!e\.hostHasInheritableConsole\}'),
     r'function \1(e){if(e.platform!=="win32")return!1;return!0}'),
    ("module-init-hide-true",
     re.compile(r'return\{detached:!1,windowsHide:!e\.hostHasInheritableConsole\}'),
     'return{detached:!1,windowsHide:!0}'),
]


def find_bundle() -> Path:
    if PKG.exists():
        return PKG
    roots = [Path(os.environ.get("APPDATA", "")) / "npm/node_modules",
             Path(os.environ.get("LOCALAPPDATA", "")) / "npm/node_modules"]
    for r in roots:
        cand = r / "@oh-my-pi/pi-coding-agent/dist/cli.js"
        if cand.exists():
            return cand
    raise SystemExit("CANNOT-MEASURE: the omp bundle was not found on this box")


def missing(text: str) -> list[str]:
    return [name for name, rx in MARKERS.items() if not rx.search(text)]


def check(path: Path) -> int:
    text = path.read_text(encoding="utf-8", errors="surrogateescape")
    gone = missing(text)
    print(f"bundle {path}  ({path.stat().st_size} B)")
    for name in MARKERS:
        print(f"  {'OK  ' if name not in gone else 'MISS'} {name}")
    if gone:
        print(f"VERDICT: REVERTED - {len(gone)} marker(s) gone ({', '.join(gone)}); a paint class is open again")
        return 1
    print("VERDICT: PATCHED")
    return 0


def apply(path: Path) -> int:
    text = path.read_text(encoding="utf-8", errors="surrogateescape")
    before = list(missing(text))
    if not before:
        print("already patched - nothing to do")
        return 0
    shutil.copy2(path, path.with_suffix(".js.bak-console-hide"))
    changed = []
    for name, rx, rep in PATCHES:
        if name in before:
            new_text, n = rx.subn(rep, text, count=1)
            if n:
                text = new_text
                changed.append(name)
    if "conpty-not-inheritable" in before:
        # The probe is one function whatever the release calls it (tmc on the
        # 2026-11-12 build, pPc on the 2026-11-17 one): read GetConsoleWindow,
        # cache the boolean.  A pseudoconsole ANSWERS non-zero there, which is
        # the whole defect, so the window class has to be consulted - by
        # pattern, because a literal drifts with every mangled identifier.
        probe = re.compile(
            r'function (\w+)\(\)\{if\((\w+)\)return \2\.value;let e=null;try\{let t=(\w+)\("kernel32\.dll",'
            r'\{GetConsoleWindow:\{args:\[\],returns:(\w+)\.ptr\}\}\);try\{let n=t\.symbols\.GetConsoleWindow\(\);'
            r'e=n!==null&&n!==0\}')

        def _with_conpty_class(m: "re.Match[str]") -> str:
            fn, cache, dlopen, ffi = m.group(1), m.group(2), m.group(3), m.group(4)
            probe_body = (
                'e=n!==null&&n!==0;if(e){try{let r=' + dlopen + '("user32.dll",'
                '{GetClassNameW:{args:[' + ffi + '.ptr,' + ffi + '.ptr,"u32"],returns:"i32"}});'
                'try{let i=new Uint16Array(64),o=r.symbols.GetClassNameW(n,i,64);'
                'let a="";for(let l=0;l<o;l++)a+=String.fromCharCode(i[l]);'
                'if(a.indexOf("PseudoConsole")>=0)e=!1}finally{r.close()}}catch{}}')
            return (
                'function ' + fn + '(){if(' + cache + ')return ' + cache + '.value;let e=null;try{let t='
                + dlopen + '("kernel32.dll",{GetConsoleWindow:{args:[],returns:' + ffi + '.ptr}});'
                'try{let n=t.symbols.GetConsoleWindow();' + probe_body + '}')

        new_text, n = probe.subn(_with_conpty_class, text, count=1)
        if n:
            text = new_text
            changed.append("conpty-not-inheritable")
    text = text.replace("\r\n", "\n")
    path.write_text(text, encoding="utf-8", errors="surrogateescape")
    print(f"patched: {', '.join(changed) or 'nothing'}  -> {path}")
    rc = hidden_exec.run(["node", "--check", str(path)]).returncode
    if rc != 0:
        print("node --check FAILED - restore the .bak-console-hide copy")
        return 2
    print("node --check ok; a NEW omp process is what proves it (the running one keeps the old code)")
    return 0 if not missing(text) else 2


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--check", action="store_true")
    ap.add_argument("--bundle", default="", help="check/apply this bundle instead of the installed one (negative-arm testing)")
    ap.add_argument("--apply", action="store_true")
    a = ap.parse_args()
    bundle = Path(a.bundle) if a.bundle else find_bundle()
    if a.apply:
        raise SystemExit(apply(bundle))
    raise SystemExit(check(bundle))
