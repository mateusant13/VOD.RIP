#!/usr/bin/env python3
"""prockill.py - kill a process NAMED BY EVIDENCE, never by a substring guess.

WHY THIS EXISTS (measured 2026-11-14): to stop a vendor app that was burning
89% of a core, the kill filter matched the app's name anywhere in the command
line. `Code.exe` -- the owner's EDITOR, with that app's folder merely OPEN in
it -- matched, and it was terminated. The mistake was not carelessness; it was
a filter shape that CANNOT express "this image, under this prefix" and instead
asked "does this string appear anywhere". A wrong kill costs unsaved work; the
filter has to be precise enough that the wrong answer is unreachable.

THE SHAPE, and each rule is a measured lesson:

  --exe NAME     match the IMAGE NAME only (case-insensitive, exact).
                 `cmdline` is NEVER consulted for identity: an argv that
                 mentions a path is not a process of that path.
  --under PATH   AND an resolved image path under this prefix (realpath, so a
                 symlinked launcher cannot slip through).
  --pid N        exactly one pid; the only form that needs no other filter.

DEFAULT IS A DRY RUN. Nothing is terminated without `--yes`, and every planned
target prints its pid, image, exe path and argv so the evidence is on screen
BEFORE the kill. `--protect` names images that must survive; a protected image
in the target set aborts the WHOLE run rather than silently skipping.

Usage:
  py -3 scripts/prockill.py --exe Something.exe --under "I:/Vendor"          # dry
  py -3 scripts/prockill.py --exe Something.exe --under "I:/Vendor" --yes    # kill
  py -3 scripts/prockill.py --pid 1234 --yes
  py -3 scripts/prockill.py --exe Foo.exe --protect Code.exe,explorer.exe --yes

Exit: 0 the plan ran (dry or real) - 2 protection tripped - 3 instrument fault
(no filter given, psutil missing).
"""
from __future__ import annotations

import argparse
import os
import sys

try:
    import psutil
except ImportError:  # pragma: no cover
    sys.exit("INSTRUMENT FAULT: psutil is not installed")


def _real(p: str | None) -> str:
    try:
        return os.path.realpath(p).lower().replace("\\", "/") if p else ""
    except Exception:  # noqa: BLE001
        return ""


def _rows():
    for p in psutil.process_iter(["pid", "name", "exe", "cmdline"]):
        try:
            info = p.info
            yield {
                "pid": info["pid"],
                "name": (info.get("name") or ""),
                "exe": _real(info.get("exe")),
                "cmdline": " ".join(info.get("cmdline") or []),
            }
        except (psutil.NoSuchProcess, psutil.AccessDenied):
            continue


def main() -> int:
    ap = argparse.ArgumentParser(add_help=True)
    ap.add_argument("--exe", default="", help="exact image name, e.g. app.exe")
    ap.add_argument("--under", default="", help="image path prefix (realpath)")
    ap.add_argument("--pid", type=int, default=0)
    ap.add_argument("--protect", default="", help="comma-separated image names that must survive")
    ap.add_argument("--yes", action="store_true", help="actually terminate (default: dry run)")
    args = ap.parse_args()

    if not (args.exe or args.pid):
        print("INSTRUMENT FAULT: give --exe (with optional --under) or --pid.")
        print("Never filter on cmdline text: that is how an editor gets killed.")
        return 3

    protected = {n.strip().lower() for n in args.protect.split(",") if n.strip()}
    want_exe = args.exe.strip().lower()
    under = _real(args.under)

    targets = []
    for r in _rows():
        if args.pid:
            if r["pid"] != args.pid:
                continue
        else:
            if r["name"].lower() != want_exe:
                continue
            if under and not r["exe"].startswith(under):
                continue
        targets.append(r)

    if not targets:
        print("no process matches the filter (nothing to do)")
        return 0

    tripped = [t for t in targets if t["name"].lower() in protected]
    if tripped:
        print("PROTECTION TRIPPED - aborting the WHOLE run, nothing was killed:")
        for t in tripped:
            print(f"   {t['name']}({t['pid']}) exe={t['exe']}")
        print("A protected image in the target set means the filter is wrong; fix it.")
        return 2

    mode = "KILL" if args.yes else "DRY RUN"
    print(f"{mode}: {len(targets)} target(s)")
    for t in targets:
        print(f"   {t['name']}({t['pid']})")
        print(f"      exe : {t['exe'] or '(unreadable)'}")
        print(f"      argv: {t['cmdline'][:120] or '(none)'}")

    if not args.yes:
        print("\nNothing was terminated. Re-run with --yes to act on the plan above.")
        return 0

    killed, failed = 0, []
    for t in targets:
        try:
            psutil.Process(t["pid"]).terminate()
            killed += 1
        except Exception as e:  # noqa: BLE001
            failed.append((t["pid"], type(e).__name__))
    print(f"\nterminated {killed}/{len(targets)}")
    for pid, why in failed:
        print(f"   pid {pid}: {why}")

    alive = [t["pid"] for t in targets if psutil.pid_exists(t["pid"])]
    print(f"still alive: {alive or 'NONE'}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
