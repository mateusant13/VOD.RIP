#!/usr/bin/env python3
"""scan.py — a bounded search over a shared tree.

WHY (measured 2026-11-26): `rg -l --no-messages serve-built I:/!watcher/state G:/Temp`
was the top ranked pressure at an interactive stutter episode — 422.6 % of one core,
13 threads, no Job Object, no ceiling in argv — and it kept running after the eval
kernel that spawned it died, so nothing could cancel it. The answer it was looking for
lived in ONE directory (`I:/!watcher/state/herdr-inbox`); the scan swept two huge
scratch roots instead. That is the defect this entry point removes: a search names the
directory that can hold the answer, and when a broad root is unavoidable it runs with
a declared budget and REFUSES instead of scanning unbounded.

Usage
    py -3 scripts/scan.py <pattern> <root> [<root> ...] [--max-files N] [--threads N]
                          [--max-bytes M] [--allow-shared] [--literal]

Exit codes
    0 matches found      1 no match      2 refused (root/budget/usage)
    3 PARTIAL — the walk hit the file budget; the hits printed are a subset and the
      answer may be outside it. Narrow the root; do not raise the budget.
"""
from __future__ import annotations

import sys as _sys
from pathlib import Path as _Path
_sys.path.insert(0, str(_Path(__file__).resolve().parent / 'lib'))
from hidden_exec import no_window_kwargs  # noqa: E402

import argparse
import os
import subprocess
import sys
import time
from pathlib import Path

# Roots that hold other tools' scratch and can hold a whole disk's worth of files.
# A search never starts at the root itself.
SHARED_ROOTS = (
    Path("G:/Temp"),
    Path("H:/VOD.RIP-data"),
    Path("I:/tmp"),
)
DEFAULT_MAX_FILES = 4000
DEFAULT_MAX_BYTES = 4 * 1024 * 1024
DEFAULT_THREADS = 2


def _under(path: Path, root: Path) -> bool:
    try:
        path.relative_to(root)
        return True
    except ValueError:
        return False


def collect(roots: list[Path], max_files: int, max_bytes: int) -> tuple[list[Path], int, bool]:
    """Bounded walk. Returns (files, bytes, truncated)."""
    files: list[Path] = []
    total = 0
    for root in roots:
        if root.is_file():
            files.append(root)
            total += root.stat().st_size
            if len(files) > max_files:
                return files[:max_files], total, True  # impl-gate: allow-SILENT-TRUNCATION — bounded walk publishes truncated=True -> rc 3 with a PARTIAL line
            continue
        for dirpath, dirnames, filenames in os.walk(root):
            dirnames[:] = [d for d in dirnames if not d.startswith((".git", "node_modules"))]
            for name in filenames:
                candidate = Path(dirpath) / name
                try:
                    size = candidate.stat().st_size
                except OSError:
                    continue
                if size > max_bytes:
                    continue
                files.append(candidate)
                total += size
                if len(files) > max_files:
                    return files[:max_files], total, True  # impl-gate: allow-SILENT-TRUNCATION — bounded walk publishes truncated=True -> rc 3 with a PARTIAL line
    return files, total, False


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(add_help=True)
    ap.add_argument("pattern")
    ap.add_argument("roots", nargs="+")
    ap.add_argument("--max-files", type=int, default=DEFAULT_MAX_FILES)
    ap.add_argument("--max-bytes", type=int, default=DEFAULT_MAX_BYTES)
    ap.add_argument("--threads", type=int, default=DEFAULT_THREADS)
    ap.add_argument("--allow-shared", action="store_true")
    ap.add_argument("--literal", action="store_true")
    args = ap.parse_args(argv)

    roots = [Path(r).resolve() for r in args.roots]
    for root in roots:
        if not root.exists():
            print(f"REFUSED: {root} does not exist")
            return 2
        for shared in SHARED_ROOTS:
            if root == shared and not args.allow_shared:
                print(
                    f"REFUSED: {root} is a shared scratch root and a recursive sweep of it is "
                    "what produced the 422.6 %-of-a-core episode (dm-b6f6c3e2c54a28c667de). "
                    f"Name the directory that can hold the answer, or pass --allow-shared."
                )
                return 2

    started = time.monotonic()
    files, total_bytes, truncated = collect(roots, args.max_files, args.max_bytes)
    walk_s = time.monotonic() - started
    print(
        f"scan: roots={len(roots)} files={len(files)} bytes={total_bytes} "
        f"walk={walk_s * 1000:.0f}ms threads<={args.threads} max_files={args.max_files}"
    )
    if not files:
        print("no match (no files in scope)")
        return 1
    partial = ""
    if truncated:
        partial = (
            f"PARTIAL: the walk hit --max-files {args.max_files}; the answer may be beyond it "
            "and the hits below are a subset. Narrow the roots instead of raising the budget."
        )
        print(partial)

    list_file = Path(os.environ.get("TEMP", ".")) / f"scan-{os.getpid()}.lst"
    list_file.write_text("\n".join(str(f) for f in files), encoding="utf-8")
    rg = ["rg", "-n", "--no-messages", "-j", str(args.threads), "-f", str(list_file)]
    if args.literal:
        rg.insert(1, "-F")
    try:
        res = subprocess.run(rg + ["--", args.pattern], capture_output=True, text=True,
                             errors="replace", timeout=600, **no_window_kwargs({}), )
        out = res.stdout
        code = res.returncode
    except FileNotFoundError:
        import re

        needle = re.compile(re.escape(args.pattern) if args.literal else args.pattern)
        out = ""
        for f in files:
            try:
                for n, line in enumerate(f.read_text(encoding="utf-8", errors="ignore").splitlines(), 1):
                    if needle.search(line):
                        out += f"{f}:{n}:{line}\n"
            except OSError:
                continue
        code = 0 if out else 1
    finally:
        try:
            list_file.unlink()
        except OSError:
            pass

    wall = time.monotonic() - started
    hits = len(out.splitlines())
    print(f"result: {hits} hit(s) in {wall * 1000:.0f}ms{' (PARTIAL)' if partial else ''}")
    if out:
        print(out, end="" if out.endswith("\n") else "\n")
    if truncated:
        return 3
    return 0 if hits else 1


if __name__ == "__main__":
    sys.exit(main())
