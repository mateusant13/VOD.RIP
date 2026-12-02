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
MEASURED EVIDENCE, NOT STDOUT: a run whose only artifact is printed text cannot
be compared to the run before it, so `--report <path outside the git tree>`
writes p50/p95/total wall, the quality counts and every missed/failing test id;
`--compare <prev.json>` pairs two reports test-by-test and refuses a previous
report that is not the same workload; `--show-misses N` prints the misses.
The repo tree is refused as a report destination on purpose: a machine-specific
measurement committed into the tree becomes evidence nobody measured.

USAGE
  py -3 scripts/fast-loop.py --dry-run           # print selection + reasons
  py -3 scripts/fast-loop.py                     # run the selected files (locked)
  py -3 scripts/fast-loop.py --changed <paths>   # explicit change set
  py -3 scripts/fast-loop.py --all --dry-run     # whole-suite selection
  py -3 scripts/fast-loop.py --self-check        # selector agrees with the suite
  py -3 scripts/fast-loop.py --report G:/Temp/fl/run.json   # write the evidence
  py -3 scripts/fast-loop.py --compare G:/Temp/fl/prev.json  # paired +N/-M
  py -3 scripts/fast-loop.py --show-misses 10    # id | latency | expected | actual | reason

Exit codes: 0 selection ran and pytest passed; the child's rc otherwise;
3 nothing selected (an empty selection must never read as green) or a requested
report/compare that cannot be measured (a passing run with no latency data is
not a green); 2 refusal (--report inside the git tree, --compare against a
report of another workload or one without latencies);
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
import math
import os
import shutil
import subprocess
import sys
import tempfile
import time
import xml.etree.ElementTree as ET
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


# ---------------------------------------------------------------------------
# Evidence: a report a later run can be paired against, not a line of stdout.
# ---------------------------------------------------------------------------
REPORT_SCHEMA = "fast-loop.report/v1"
COMPARE_SCHEMA = "fast-loop.compare/v1"
COMPARE_FLOOR_MS = 2.0
COMPARE_FLOOR_REL = 0.10
_WHY_CHARS = 200


def _test_rel(name: str) -> str:
    return _norm(f"{TESTS.relative_to(ROOT).as_posix()}/{name}")


def _percentile(values: list[float], q: float) -> float | None:
    if not values:
        return None
    s = sorted(values)
    return round(s[min(len(s) - 1, math.ceil(q * (len(s) - 1)))], 3)


def _one_line(text: str) -> str:
    return " ".join(str(text or "").split())[:_WHY_CHARS]


def _case_uid(file: str, classname: str, name: str) -> str:
    rel = _norm(file) if file else "<?>"
    module = rel[:-3].replace("/", ".") if rel.endswith(".py") else ""
    cls = classname or ""
    if module and cls.startswith(module + "."):
        cls = cls[len(module) + 1:]
    return f"{rel}::{cls}::{name}" if cls else f"{rel}::{name}"


def _parse_junit(path: Path) -> tuple[list[dict], str]:
    if not path.is_file():
        return [], f"no junit report at {path} (pytest never finished the run?)"
    try:
        root = ET.parse(path).getroot()
    except (OSError, ET.ParseError) as exc:
        return [], f"junit report unreadable ({type(exc).__name__}: {exc})"
    rows: list[dict] = []
    for case in root.iter("testcase"):
        try:
            ms = round(float(case.get("time") or 0.0) * 1000.0, 3)
        except ValueError:
            ms = 0.0
        node = case.find("failure")
        status, why = "passed", ""
        if node is not None:
            status, why = "failed", _one_line(node.get("message") or (node.text or ""))
        else:
            node = case.find("error")
            if node is not None:
                status, why = "error", _one_line(node.get("message") or (node.text or ""))
            else:
                node = case.find("skipped")
                if node is not None:
                    status, why = "skipped", _one_line(node.get("message") or (node.text or ""))
        rows.append({"id": _case_uid(case.get("file", ""), case.get("classname", ""),
                                     case.get("name", "")),
                     "ms": ms, "status": status, "reason": why,
                     "file": _norm(case.get("file", ""))})
    if not rows:
        return [], "junit report holds 0 testcase (nothing was collected)"
    return rows, ""


def _workload(files: list[str], include_all: bool) -> dict:
    ordered = sorted(files)
    digest = hashlib.sha256("\n".join(ordered).encode("utf-8")).hexdigest()
    return {"key": "sha256:" + digest, "files": ordered, "file_count": len(ordered),
            "include_all": bool(include_all)}


def _report(workload: dict, rows: list[dict], files: list[str], *,
            wall_s: float, rc: int, unusable: str) -> dict:
    counts = {k: sum(1 for r in rows if r["status"] == k)
              for k in ("passed", "failed", "error", "skipped")}
    executed = [r for r in rows if r["status"] != "skipped"]
    latencies = [r["ms"] for r in executed]
    seen = {r["file"] for r in rows if r["file"]}
    no_tests = [] if unusable else [f for f in sorted(files) if _test_rel(f) not in seen]
    misses = [{"id": r["id"], "latency_ms": r["ms"], "expected": "pass",
               "actual": r["status"], "reason": r["reason"] or r["status"]}
              for r in rows if r["status"] in ("failed", "error")]
    misses += [{"id": _test_rel(f), "latency_ms": None, "expected": ">=1 testcase",
                "actual": "0 testcases",
                "reason": "selected module produced no testcase — it holds none, or "
                          "collection aborted before it ran"}
               for f in no_tests]
    misses.sort(key=lambda m: (-1.0 if m["latency_ms"] is None else m["latency_ms"]),
                reverse=True)
    return {
        "schema": REPORT_SCHEMA,
        "created_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "workload": workload,
        "pytest_rc": rc,
        "total_wall_s": round(wall_s, 3),
        "p50_ms": _percentile(latencies, 0.50),
        "p95_ms": _percentile(latencies, 0.95),
        "max_ms": round(max(latencies), 3) if latencies else None,
        "latency_samples": len(latencies),
        "latency_basis": "per-test junit `time` (setup+call+teardown), skipped excluded",
        "latency_error": unusable,
        "quality": {
            "tests_total": len(rows),
            "passed": counts["passed"],
            "failed": counts["failed"],
            "errors": counts["error"],
            "skipped": counts["skipped"],
            "pass_rate": round(counts["passed"] / len(rows), 4) if rows else None,
            "misses": len(misses),
            "files_selected": len(files),
            "files_with_no_tests": no_tests,
        },
        "per_test_ms": {r["id"]: r["ms"] for r in executed},
        "misses": misses,
    }


def _workload_gate(previous: dict, current_workload: dict, previous_path: str) -> str:
    prev_w = previous.get("workload") if isinstance(previous.get("workload"), dict) else {}
    prev_key = str(prev_w.get("key") or "")
    cur_key = str((current_workload or {}).get("key") or "")
    if not prev_key:
        return (f"{previous_path} has no workload.key — it is not a fast-loop report, "
                f"so there is nothing to pair this run with")
    if prev_key != cur_key:
        return (f"workload key mismatch: {previous_path} is {prev_key} "
                f"({prev_w.get('file_count')} file(s)) but this run is {cur_key} "
                f"({(current_workload or {}).get('file_count')} file(s)); "
                f"re-run with the same change set")
    return ""


def _compare(current: dict, previous: dict, previous_path: str) -> tuple[dict | None, str]:
    cur_w = current.get("workload") if isinstance(current.get("workload"), dict) else {}
    why = _workload_gate(previous, cur_w, previous_path)
    if why:
        return None, why
    prev_key = str((previous.get("workload") or {}).get("key") or "")
    prev_ms = previous.get("per_test_ms")
    if not isinstance(prev_ms, dict) or not prev_ms:
        return None, (f"{previous_path} carries no per-test latencies "
                      f"(latency_error={previous.get('latency_error') or 'not recorded'!r}); "
                      f"nothing can be paired")
    cur_ms = current.get("per_test_ms") or {}
    improved: list[dict] = []
    regressed: list[dict] = []
    for tid in sorted(set(prev_ms) & set(cur_ms)):
        try:
            before, after = float(prev_ms[tid]), float(cur_ms[tid])
        except (TypeError, ValueError):
            continue
        delta = before - after
        if abs(delta) > max(COMPARE_FLOOR_MS, COMPARE_FLOOR_REL * before):
            row = {"id": tid, "previous_ms": before, "current_ms": after,
                   "delta_ms": round(delta, 3)}
            (improved if delta > 0 else regressed).append(row)
    improved.sort(key=lambda r: -r["delta_ms"])
    regressed.sort(key=lambda r: r["delta_ms"])
    only_prev = sorted(set(prev_ms) - set(cur_ms))
    only_cur = sorted(set(cur_ms) - set(prev_ms))
    return {
        "schema": COMPARE_SCHEMA,
        "previous": previous_path,
        "workload_key": prev_key,
        "threshold": f"max({COMPARE_FLOOR_MS:g} ms, {COMPARE_FLOOR_REL:.0%} of previous)",
        "improved": improved,
        "regressed": regressed,
        "unchanged": len(set(prev_ms) & set(cur_ms)) - len(improved) - len(regressed),
        "only_in_previous": only_prev,
        "only_in_current": only_cur,
    }, ""


def _miss_lines(misses: list[dict], limit: int | None) -> list[str]:
    if not misses:
        return ["fast-loop: 0 misses (every selected test passed, every selected module "
                "produced a testcase)"]
    shown = misses if not limit else misses[:limit]
    lines = ["fast-loop: misses — id | latency | expected | actual | reason"]
    for m in shown:
        lat = m.get("latency_ms")
        ms = f"{lat:.1f} ms" if isinstance(lat, (int, float)) else "—"
        lines.append(f"  {m['id']} | {ms} | {m['expected']} | {m['actual']} | {m['reason']}")
    if limit and len(misses) > limit:
        lines.append(f"  … {len(misses) - limit} more miss(es); --show-misses 0 prints all")
    return lines


def _git_tree_root() -> Path:
    try:
        r = subprocess.run(["git", "rev-parse", "--show-toplevel"], cwd=ROOT,
                           capture_output=True, text=True, timeout=20,
                           **no_window_kwargs({}))
        if r.returncode == 0 and r.stdout.strip():
            return Path(r.stdout.strip()).resolve()
    except (OSError, subprocess.SubprocessError):
        pass
    return ROOT.resolve()


def _report_target(raw: str) -> tuple[Path | None, str]:
    try:
        path = Path(raw).expanduser()
        if not path.is_absolute():
            path = Path.cwd() / path
        path = path.resolve()
    except (OSError, ValueError) as exc:
        return None, f"cannot resolve --report {raw!r} ({type(exc).__name__}: {exc})"
    tree = _git_tree_root()
    if path == tree or path.is_relative_to(tree):
        return None, (f"--report {path} is inside the git tree ({tree}); write the report "
                      f"outside it, e.g. G:/Temp/fast-loop/run.json")
    return path, ""


def _write_report(path: Path, doc: dict) -> int:
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp.write_text(json.dumps(doc, indent=2) + "\n", encoding="utf-8", newline="\n")
        os.replace(tmp, path)
    except OSError as exc:
        try:
            tmp.unlink()
        except OSError:
            pass
        print(f"fast-loop: REPORT CANNOT-MEASURE — write to {path} failed "
              f"({type(exc).__name__}: {exc})")
        return 2
    return 0


def _load_report(path: str) -> tuple[dict | None, str]:
    try:
        doc = json.loads(Path(path).expanduser().read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        return None, f"cannot read previous report {path} ({type(exc).__name__}: {exc})"
    if not isinstance(doc, dict):
        return None, f"previous report {path} is not a JSON object"
    return doc, ""


def _run_pytest(files: list[str], timeout_s: int, junit: Path | None = None) -> int:
    cmd = ["node", "scripts/heavy-lock.mjs", "--timeout", str(timeout_s), "--",
           sys.executable, "-m", "pytest", *[f"backend/tests/{f}" for f in files],
           "-q", "-p", "no:randomly", "-p", "no:cacheprovider"]
    if junit is not None:
        cmd += ["-o", "junit_suite_name=fast-loop", "--junitxml", str(junit)]
    print("fast-loop: " + " ".join(cmd), flush=True)
    return subprocess.run(cmd, cwd=ROOT, timeout=timeout_s + 120, **no_window_kwargs({})).returncode


def _fmt_ms(value: float | None) -> str:
    return "CANNOT-MEASURE" if value is None else f"{value:.1f} ms"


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
    ap.add_argument("--report", metavar="PATH", default=None,
                    help="write this run's evidence (p50/p95/wall/quality/misses) to PATH; "
                         "PATH must be outside the git tree")
    ap.add_argument("--compare", metavar="PREV", default=None,
                    help="pair this run against a previous --report of the SAME workload")
    ap.add_argument("--show-misses", type=int, metavar="N", default=None,
                    help="print missed/failing ids as `id | latency | expected | actual | "
                         "reason`; 0 prints all")
    args = ap.parse_args(argv)

    if args.self_check:
        rc = self_check()
        print(f"fast-loop: self-check wall {time.perf_counter() - t0:.2f}s")
        return rc

    if args.show_misses is not None and args.show_misses < 0:
        ap.error("--show-misses must be >= 0 (0 prints every miss)")
    reporting = args.report is not None or args.compare is not None or args.show_misses is not None
    report_path: Path | None = None
    if args.report is not None:
        report_path, why = _report_target(args.report)
        if report_path is None:
            print(f"fast-loop: REFUSED {why}")
            return 2
    if reporting and args.dry_run:
        print("fast-loop: REFUSED --report/--compare/--show-misses need a real run; --dry-run "
              "measures nothing, and a report of a run that did not happen is not evidence")
        return 2
    previous: dict | None = None
    if args.compare is not None:
        previous, why = _load_report(args.compare)
        if previous is None:
            print(f"fast-loop: REFUSED {why}")
            return 2

    changed, source = ({_norm(p) for p in args.changed}, "--changed") if args.changed \
        else _git_changed()
    files, why, stats = select(changed, include_all=args.all)
    sel_s = time.perf_counter() - t0
    workload = _workload(files, args.all)
    if previous is not None:
        mismatch = _workload_gate(previous, workload, args.compare)
        if mismatch:
            print(f"fast-loop: REFUSED {mismatch}")
            return 2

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

    tmpdir = Path(tempfile.mkdtemp(prefix="vodrip-fast-loop-")) if reporting else None
    junit = (tmpdir / "junit.xml") if tmpdir is not None else None
    rc = _run_pytest(files, args.timeout, junit)
    print(f"fast-loop: pytest rc={rc}, wall {time.perf_counter() - t0:.1f}s")
    if not reporting:
        return rc
    wall = time.perf_counter() - t0
    try:
        rows, unusable = _parse_junit(junit) if junit is not None else ([], "")
    finally:
        if tmpdir is not None:
            shutil.rmtree(tmpdir, ignore_errors=True)
    if unusable:
        print(f"fast-loop: CANNOT-MEASURE latency/misses — {unusable}")
    doc = _report(workload, rows, files, wall_s=wall, rc=rc, unusable=unusable)

    report_rc = 0
    if report_path is not None:
        report_rc = _write_report(report_path, doc)
        if report_rc == 0:
            print(f"fast-loop: report -> {report_path} (p50 {_fmt_ms(doc['p50_ms'])}, "
                  f"p95 {_fmt_ms(doc['p95_ms'])}, wall {doc['total_wall_s']:.2f}s, "
                  f"{doc['quality']['misses']} miss(es), rc {rc})")
    if args.show_misses is not None:
        for line in _miss_lines(doc["misses"], args.show_misses):
            print(line)

    comparison: dict | None = None
    if previous is not None:
        if unusable:
            print(f"fast-loop: COMPARE CANNOT-MEASURE — this run carries no per-test "
                  f"latencies ({unusable})")
            return report_rc or (3 if rc == 0 else rc)
        comparison, why = _compare(doc, previous, args.compare)
        if comparison is None:
            print(f"fast-loop: REFUSED {why}")
            return 2
        print(f"fast-loop: compare vs {args.compare} — workload key "
              f"{comparison['workload_key']} OK")
        print(f"fast-loop: paired +{len(comparison['improved'])} improved / "
              f"-{len(comparison['regressed'])} regressed "
              f"(unchanged {comparison['unchanged']}, "
              f"only-prev {len(comparison['only_in_previous'])}, "
              f"only-cur {len(comparison['only_in_current'])}; "
              f"significance {comparison['threshold']})")
        for row in comparison["improved"]:
            print(f"  + {row['id']} {row['previous_ms']:.1f} -> "
                  f"{row['current_ms']:.1f} ms ({row['delta_ms']:+.1f})")
        for row in comparison["regressed"]:
            print(f"  - {row['id']} {row['previous_ms']:.1f} -> "
                  f"{row['current_ms']:.1f} ms ({row['delta_ms']:+.1f})")
        if comparison["only_in_previous"] or comparison["only_in_current"]:
            print(f"  unpaired: {len(comparison['only_in_previous'])} only in the previous "
                  f"report, {len(comparison['only_in_current'])} only here "
                  f"(counted in neither +N nor -M)")

    if args.json:
        print(json.dumps({"report": str(report_path) if report_path is not None else None,
                          "workload": workload,
                          "p50_ms": doc["p50_ms"], "p95_ms": doc["p95_ms"],
                          "total_wall_s": doc["total_wall_s"],
                          "quality": doc["quality"], "misses": doc["misses"],
                          "comparison": comparison}, indent=2))
    if report_rc != 0:
        return report_rc
    if unusable and rc == 0:
        return 3
    return rc


if __name__ == "__main__":
    raise SystemExit(main())
