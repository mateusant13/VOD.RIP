#!/usr/bin/env python3
"""fast-loop.py — the one cached/filtered inner-loop command for this repo.

WHY (measured 2026-11-26, `revival/FRICTION.json` `friction.inner_test_loop`):
the primary edit -> test -> verify loop had no single command. A lane either ran
`py -3 -m pytest backend/tests/<file>.py` after guessing the file, or ran the
suite. Measured baseline on this box: `pytest backend/tests/test_yt_gate.py`
= 51.9 s of pytest, and a wrong guess pays that twice.

This selector answers "which test files cover what I just changed" from the SAME
dependency machinery the suite already trusts (`backend/tests/impact_plugin.py`:
`_import_targets` / `_resolve`), prints why each file was selected, and runs only
those through `scripts/heavy-lock.mjs`.

WHY A CACHE: `impact_plugin.closure_info()` re-parses a whole transitive
closure per test module — measured 2.3 s for ONE module and there are 572, so
asking it 572 times is ~20 min. The same edges over all of `backend/` cost
~5 s ONCE. The cache is keyed by per-file sha256+size, so an edited file is
always re-parsed; a corrupt or missing cache means "parse again", never "select
less". `--self-check` proves the cached graph is set-equal to
`impact_plugin.closure_info()` on real modules.

USAGE
  py -3 scripts/fast-loop.py --dry-run           # print selection + reasons
  py -3 scripts/fast-loop.py                     # run the selected files (locked)
  py -3 scripts/fast-loop.py --changed <paths>   # explicit change set
  py -3 scripts/fast-loop.py --all --dry-run     # whole-suite selection
  py -3 scripts/fast-loop.py --self-check        # selector agrees with the suite

Exit codes: 0 selection ran and pytest passed; the child's rc otherwise;
3 nothing selected (an empty selection must never read as green);
--self-check: 0 equal, 1 drift.
"""
from __future__ import annotations

import sys as _sys
from pathlib import Path as _Path
_sys.path.insert(0, str(_Path(__file__).resolve().parent / 'lib'))
from hidden_exec import no_window_kwargs  # noqa: E402

import argparse
import hashlib
import json
import os
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
BACKEND = ROOT / "backend"
TESTS = BACKEND / "tests"
GRAPH_CACHE = BACKEND / ".import-graph.json"
GRAPH_SCHEMA = 1
# A test that needs the network, a browser or an ASR model is not an inner loop.
_LIVE_MARKERS = ("_e2e_real", "_real", "live_", "_browser")

if str(TESTS) not in sys.path:
    sys.path.insert(0, str(TESTS))
if str(BACKEND) not in sys.path:
    sys.path.insert(0, str(BACKEND))


def _norm(p: str) -> str:
    p = str(p).replace("\\", "/")
    return p[2:] if p.startswith("./") else p


def _git_changed() -> tuple[set[str], str]:
    """AGAINST the merge base is deliberately not used: a lane's own diff is
    `HEAD` + untracked, which is what it just edited."""
    out: set[str] = set()
    try:
        for args in (["diff", "--name-only", "HEAD"], ["ls-files", "--others", "--exclude-standard"]):
            r = subprocess.run(["git", *args], cwd=ROOT, capture_output=True, text=True, timeout=20, **no_window_kwargs({}))
            if r.returncode != 0:
                return set(), f"git {args[0]} failed rc={r.returncode}"
            out |= {_norm(p) for p in r.stdout.split() if p.strip()}
    except (OSError, subprocess.SubprocessError) as exc:
        return set(), f"git unavailable ({type(exc).__name__})"
    return out, "git diff HEAD + untracked"


def _is_live(name: str) -> bool:
    return any(m in name for m in _LIVE_MARKERS)


def _file_key(path: Path) -> dict:
    data = path.read_bytes()
    return {"sha256": hashlib.sha256(data).hexdigest(), "size": len(data)}


def _walk(entry: dict, edges: dict[str, list[str]]) -> set[str]:
    seen: set[str] = set()
    stack = list(entry.get("imports") or [])
    while stack:
        cur = stack.pop()
        if cur in seen:
            continue
        seen.add(cur)
        stack.extend(edges.get(cur, ()))
    return seen


def _load_graph(py_files: list[Path]) -> tuple[dict, list[Path]]:
    graph: dict = {}
    if GRAPH_CACHE.is_file():
        try:
            doc = json.loads(GRAPH_CACHE.read_text(encoding="utf-8"))
            if doc.get("schema") == GRAPH_SCHEMA and isinstance(doc.get("files"), dict):
                graph = doc["files"]
        except (OSError, ValueError):
            graph = {}
    todo: list[Path] = []
    for path in py_files:
        rel = _norm(path.relative_to(ROOT))
        hit = graph.get(rel)
        if isinstance(hit, dict):
            key = _file_key(path)
            if hit.get("sha256") == key["sha256"] and hit.get("size") == key["size"]:
                continue
        todo.append(path)
    return graph, todo


def _parse_edges(paths: list[Path], graph: dict) -> None:
    """Mirror `impact_plugin._closure` EXACTLY — same `_import_targets`, same
    `_resolve(dotted, [backend, file.parent])`, same `is_relative_to(root)`
    filter. A selector that disagrees with the suite is a silent green."""
    import impact_plugin as ip

    root = BACKEND.parent
    for path in paths:
        rel = _norm(path.relative_to(ROOT))
        edges: list[str] = []
        if path.is_relative_to(BACKEND):
            for _base, dotted in ip._import_targets(path):
                cand = ip._resolve(dotted, [BACKEND, path.parent])
                if cand is None or not cand.is_relative_to(root):
                    continue
                target = _norm(cand.relative_to(ROOT))
                if target != rel and target not in edges:
                    edges.append(target)
        key = _file_key(path)
        graph[rel] = {"sha256": key["sha256"], "size": key["size"], "imports": edges}


def _save_graph(graph: dict) -> None:
    try:
        tmp = GRAPH_CACHE.with_name(GRAPH_CACHE.name + ".tmp")
        tmp.write_text(json.dumps({"schema": GRAPH_SCHEMA, "files": graph},
                                  sort_keys=True, separators=(",", ":")) + "\n",
                       encoding="utf-8", newline="\n")
        os.replace(tmp, GRAPH_CACHE)
    except OSError:
        pass  # advisory cache: a write failure must never fail the loop


def _build() -> tuple[dict, dict]:
    py_files = sorted(p for p in BACKEND.rglob("*.py") if "__pycache__" not in p.parts)
    graph, todo = _load_graph(py_files)
    if todo:
        _parse_edges(todo, graph)
        _save_graph(graph)
    stats = {"py_files": len(py_files), "parsed": len(todo),
             "cached": len(py_files) - len(todo)}
    return graph, stats


def select(changed: set[str], *, include_all: bool) -> tuple[list[str], list[tuple[str, list[str]]], dict]:
    graph, stats = _build()
    edges = {k: v["imports"] for k, v in graph.items()}
    hit: list[tuple[str, list[str]]] = []
    for path in sorted(TESTS.glob("test_*.py")):
        if _is_live(path.name):
            continue
        rel = _norm(path.relative_to(ROOT))
        entry = graph.get(rel)
        if entry is None:
            hit.append((path.name, ["<not in graph>"]))
            continue
        closure = _walk(entry, edges) | {rel}
        closure |= {r[len("backend/"):] for r in closure if r.startswith("backend/")}
        inter = sorted(closure & changed)
        if inter or include_all:
            hit.append((path.name, inter or ["<--all>"]))
    return [f for f, _ in hit], hit, stats


def self_check() -> int:
    """Prove the cached graph IS the suite's own closure, on real modules.

    Three modules: cheapest, median and largest closure — the largest is the one
    with depth-3 edges, and it costs ~5.8 s alone, so a wider sample would not
    fit the 15 s gate budget this check has to live inside.
    """
    import impact_plugin as ip

    graph, _stats = _build()
    edges = {k: v["imports"] for k, v in graph.items()}
    tests = sorted(t for t in TESTS.glob("test_*.py") if not _is_live(t.name))
    ranked = sorted(tests, key=lambda t: len(_walk(
        graph.get(_norm(t.relative_to(ROOT)), {"imports": []}), edges)))
    chosen = [ranked[i] for i in {0, len(ranked) // 2, len(ranked) - 1}]
    bad: list[str] = []
    for path in chosen:
        rel = _norm(path.relative_to(ROOT))
        entry = graph.get(rel)
        if entry is None:
            bad.append(f"{path.name}: absent from graph")
            continue
        mine = _walk(entry, edges) | {rel}
        _sha, _cs, closure = ip.closure_info(path.resolve(), BACKEND)
        theirs = {_norm(r) for r in closure} | {rel}
        if mine != theirs:
            bad.append(f"{path.name}: missing={sorted(theirs - mine)[:3]} "
                       f"extra={sorted(mine - theirs)[:3]}")
    for line in bad:
        print("fast-loop: SELF-CHECK FAIL " + line)
    print(f"fast-loop: self-check {'FAIL' if bad else 'PASS'} — {len(chosen)} module(s) "
          f"compared against impact_plugin.closure_info(), graph {len(graph)} py files")
    return 1 if bad else 0


def _run_pytest(files: list[str], timeout_s: int) -> int:
    cmd = ["node", "scripts/heavy-lock.mjs", "--timeout", str(timeout_s), "--",
           sys.executable, "-m", "pytest", *[f"backend/tests/{f}" for f in files],
           "-q", "-p", "no:randomly", "-p", "no:cacheprovider"]
    print("fast-loop: " + " ".join(cmd), flush=True)
    return subprocess.run(cmd, cwd=ROOT, timeout=timeout_s + 120, **no_window_kwargs({})).returncode


def main(argv: list[str] | None = None) -> int:
    t0 = time.perf_counter()
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--dry-run", action="store_true", help="print the selection, run nothing")
    ap.add_argument("--all", action="store_true", help="select every non-live test file")
    ap.add_argument("--changed", nargs="*", default=None,
                    help="explicit changed files (repo-relative); overrides git")
    ap.add_argument("--timeout", type=int, default=1800, help="heavy-lock timeout, seconds")
    ap.add_argument("--json", action="store_true", help="machine-readable output")
    ap.add_argument("--self-check", action="store_true",
                    help="prove the cached graph equals impact_plugin.closure_info()")
    args = ap.parse_args(argv)

    if args.self_check:
        rc = self_check()
        print(f"fast-loop: self-check wall {time.perf_counter() - t0:.2f}s")
        return rc

    changed, source = ({_norm(p) for p in args.changed}, "--changed") if args.changed \
        else _git_changed()
    files, why, stats = select(changed, include_all=args.all)
    sel_s = time.perf_counter() - t0

    if args.json:
        print(json.dumps({"changed": sorted(changed), "changed_source": source,
                          "selected": files, "why": {f: w for f, w in why},
                          "select_s": round(sel_s, 3), **stats}, indent=2))
    else:
        print(f"fast-loop: {len(changed)} changed path(s) from {source}; "
              f"selected {len(files)} test file(s) in {sel_s:.2f}s "
              f"(graph {stats['py_files']} py files, {stats['parsed']} parsed, "
              f"{stats['cached']} cached)")
        for name, covering in why:
            shown = ", ".join(covering[:4]) + (", …" if len(covering) > 4 else "")
            print(f"  {name} <- {shown}")
        if not files:
            print("fast-loop: NOTHING SELECTED (no test module's closure touches the change); "
                  "pass --all to run the suite, --changed to state the change explicitly")

    if args.dry_run:
        print(f"fast-loop: dry-run, wall {time.perf_counter() - t0:.2f}s")
        return 0 if files else 3
    if not files:
        return 3

    rc = _run_pytest(files, args.timeout)
    print(f"fast-loop: pytest rc={rc}, wall {time.perf_counter() - t0:.1f}s")
    return rc


if __name__ == "__main__":
    raise SystemExit(main())
