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
  py -3 scripts/prockill.py --exe Something.exe --under "<dir-with-your-exes>"          # dry
  py -3 scripts/prockill.py --exe Something.exe --under "<dir-with-your-exes>" --yes    # kill
  py -3 scripts/prockill.py --pid 1234 --yes
  py -3 scripts/prockill.py --exe Foo.exe --protect Code.exe,explorer.exe --yes

Exit: 0 the plan ran AND (with --yes) every target is gone
      2 no target matched, a protected image was in the set, or a kill did not
        complete - in all three the purge did NOT happen as asked
      3 instrument fault (no filter at all, psutil missing)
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


def _under_prefix(under: str) -> str:
    """`under` as a CONTAINMENT prefix, with its separator.

    Review finding 8, measured on one vendor tree: `realpath` lowercased it to
    `.../vendor` and `.../vendor2/app.exe`.startswith(".../vendor")` was True --
    so naming one directory selected the sibling `vendor2\app.exe` and
    `vendor-old\app.exe` and would have terminated them. Requiring the trailing
    separator makes the sibling directory its own, which is the whole point of
    naming a directory.
    """
    p = _real(under)
    if not p:
        return ""
    return p if p.endswith("/") else p + "/"


def _exe_under(exe: str, prefix: str) -> bool:
    """True when the executable is INSIDE `prefix`, not merely spelled like it."""
    if not prefix:
        return True
    return exe == prefix.rstrip("/") or exe.startswith(prefix)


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
    under = _under_prefix(args.under)

    targets = []
    for r in _rows():
        if args.pid and r["pid"] != args.pid:
            continue
        # N3 (review): `--pid` used to DISCARD --exe/--under entirely, so
        # `--pid N --under <dir> --yes` killed pid N wherever it lived. A
        # filter the operator typed is a guard, never a decoration: every
        # filter given must agree, in every form.
        if want_exe and r["name"].lower() != want_exe:
            continue
        if under and not _exe_under(r["exe"], under):
            continue
        targets.append(r)

    if not targets:
        # Review finding 10: a typo'd --exe, or a vendor rename, made the purge
        # a permanent no-op reporting the same 0 as success. Exit 2 says the
        # filter found nothing, which is a fact the caller must see.
        print("no process matches the filter (nothing to do)")
        print("VERDICT: NO MATCH - the filter selected nothing; check --exe/--under.")
        return 2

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
    procs = []
    for t in targets:
        try:
            proc = psutil.Process(t["pid"])
            proc.terminate()
            procs.append((t["pid"], proc))
            killed += 1
        except Exception as e:  # noqa: BLE001
            failed.append((t["pid"], type(e).__name__))
    print(f"\nterminated {killed}/{len(targets)}")
    for pid, why in failed:
        print(f"   pid {pid}: {why}")

    # `terminate()` is a REQUEST. Reporting success from it is how "0/N killed"
    # printed exit 0 (review finding 9). Wait for the exit, then judge.
    still = []
    for pid, proc in procs:
        try:
            proc.wait(timeout=10)
        except psutil.TimeoutExpired:
            still.append(pid)
        except Exception:  # noqa: BLE001
            if psutil.pid_exists(pid):
                still.append(pid)
    print(f"still alive after 10 s: {still or 'NONE'}")
    if failed or still:
        print("VERDICT: INCOMPLETE - some targets were not terminated.")
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
