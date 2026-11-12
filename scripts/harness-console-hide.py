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

Four markers, each one a place where the wrong premise was used:
  adn()  `let r=<anything>` -> `let r=!0`            (the shell spawn: every bash call)
  ZSt()  always true on win32                        (python / ida children)
  lFa()  `windowsHide:!0`                            (module-init spawn flags)
  tmc()  a pseudoconsole is NOT an inheritable console (GetClassNameW contains PseudoConsole)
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

MARKERS = {
    "adn-windowsHide": re.compile(r'function adn\(e,t\)\{.{0,300}?let r=!0,'),
    "ZSt-always-hide": re.compile(r'function ZSt\(e\)\{if\(e\.platform!=="win32"\)return!1;return!0\}'),
    "lFa-always-hide": re.compile(r'return\{detached:!1,windowsHide:!0\}'),
    "conpty-not-inheritable": re.compile(r'PseudoConsole'),
}

PATCHES = [
    # (name, pattern, replacement)
    ("adn-windowsHide",
     re.compile(r'(function adn\(e,t\)\{let n=e\.args\?\?\[\];if\(t\.platform!=="win32"\).{0,200}?)let r=[^,;]+?,'),
     r'\1let r=!0,'),
    ("ZSt-always-hide",
     re.compile(r'function ZSt\(e\)\{if\(e\.platform!=="win32"\)return!1;return!e\.hostHasInheritableConsole\}'),
     'function ZSt(e){if(e.platform!=="win32")return!1;return!0}'),
    ("lFa-always-hide",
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
        old = ('function tmc(){if(odn)return odn.value;let e=null;try{'
               'let t=Zfc("kernel32.dll",{GetConsoleWindow:{args:[],returns:emc.ptr}});'
               'try{let n=t.symbols.GetConsoleWindow();e=n!==null&&n!==0}finally{t.close()}}'
               'catch{e=null}return odn={value:e},e}')
        new = ('function tmc(){if(odn)return odn.value;let e=null;try{'
               'let t=Zfc("kernel32.dll",{GetConsoleWindow:{args:[],returns:emc.ptr}});'
               'try{let n=t.symbols.GetConsoleWindow();e=n!==null&&n!==0;'
               'if(e){try{let r=Zfc("user32.dll",{GetClassNameW:{args:[emc.ptr,emc.ptr,"u32"],returns:"i32"}});'
               'try{let i=new Uint16Array(64),o=r.symbols.GetClassNameW(n,i,64);'
               'let a="";for(let l=0;l<o;l++)a+=String.fromCharCode(i[l]);'
               'if(a.indexOf("PseudoConsole")>=0)e=!1}finally{r.close()}}catch{}}}'
               'finally{t.close()}}catch{e=null}return odn={value:e},e}')
        if old in text:
            text = text.replace(old, new, 1)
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
