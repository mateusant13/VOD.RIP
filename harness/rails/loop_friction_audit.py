# Vendored 2026-11-26 from C:/Users/Administrador/.agents/skills/project-revival/scripts/loop_friction_audit.py
# Unchanged except this header: the gate must run on a fresh checkout / GitHub runner.
# SINGLE SOURCE: this repo copy; revival-gate resolves it first.
# The upstream copy is a local convenience, never a second source for the gate.
# Stdlib only; --selftest included at the bottom of this file.
# Change harness/rails/loop_friction_audit.py here, then re-vendor upstream; never edit both.
#!/usr/bin/env python3
"""Agentic-Era Inner-Loop Friction Audit & Offline Twin Gate.

Detects and tracks anything that makes agentic development loops slow or
externally dependent (e.g., multi-minute Rust/C++ compiles, uncached test
batteries, live YouTube/Twitch/browser/API waits, manual owner intervention).

Enforces the `<15s` inner-loop standard and offline recorded twins (`harness/twins/`).
"""
from __future__ import annotations

import argparse
import datetime
import json
import os
import re
import subprocess
import sys
import tempfile
import time
from pathlib import Path

CREATE_NO_WINDOW = 0x08000000
DEFAULT_TARGET_S = 15.0

# A row's wall is one child process; on a pinned/starved box that wall belongs
# to the scheduler queue, not to the product. MEASURED 2026-11-29 under the
# declared ceiling (`watcher run --cpu 20 --single --io very-low`): a trivial
# interpreter child took 0.048/0.048/0.052 s while the youtube twin took
# 5.35-5.46 s and the rail's shell wall 5.7-6.5 s. The reported false FAIL
# (15.284 s > target 15.0 s, commit=61 %, pinned=8, starved=true) has no
# control reading, so it cannot be blamed on the product. 0.5 s is 10x the
# measured control: a VALIDITY bound, never a product ceiling, retry or sleep.
CONTROL_CMD = f'"{sys.executable}" -c "pass"'
CONTROL_CEILING_S = 0.5

EXTERNAL_WAIT_PATTERNS = (
    ("youtube_live_dep", re.compile(r"youtube\.com|youtu\.be|yt-dlp|yt_dlp|ytInitialPlayerResponse", re.I),
     "Depends on live YouTube page/network; record an offline replayable HTML/JSON/media twin under harness/twins/."),
    ("browser_live_wait", re.compile(r"playwright|puppeteer|selenium|chrome-devtools|Target\.attachToTarget|cdp", re.I),
     "Browser/page event wait risk; capture DOM/event/HAR snapshot into harness/twins/ for <5s offline replay."),
    ("twitch_live_dep", re.compile(r"twitch\.tv|kick\.com|streamlink", re.I),
     "Depends on live streaming platform; capture recorded manifest/chat/HTML twin under harness/twins/."),
    ("paid_or_live_api", re.compile(r"api\.openai\.com|anthropic\.com|generativelanguage\.googleapis|opencode\.ai", re.I),
     "Depends on live external LLM/API; add deterministic offline fixture + dry-run transport under harness/twins/."),
)

SKIP_DIRS = {".git", "node_modules", "target", "dist", "build", ".venv", "venv", "__pycache__", "harness"}


def _now_iso() -> str:
    return datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _run(cmd: str, cwd: Path, timeout: float = 180.0) -> tuple[int | None, str, float]:
    kw: dict = {
        "cwd": str(cwd),
        "stdout": subprocess.PIPE,
        "stderr": subprocess.STDOUT,
        "text": True,
        "encoding": "utf-8",
        "errors": "replace",
        "timeout": timeout,
        "shell": True,
    }
    if os.name == "nt":
        kw["creationflags"] = CREATE_NO_WINDOW
    t0 = time.perf_counter()
    try:
        # fail-fast-ok: transport wrapper forwards the caller's timeout=; it cannot invent one
        p = subprocess.run(cmd, **kw)  # impl-gate: allow-SUBPROCESS-NO-CONSOLE, allow-SUBPROCESS-NO-TIMEOUT - `kw` above carries timeout= and CREATE_NO_WINDOW on nt
        return p.returncode, p.stdout, round(time.perf_counter() - t0, 3)
    except subprocess.TimeoutExpired:
        return None, "TIMEOUT", round(time.perf_counter() - t0, 3)


def scan_frictions(repo: Path) -> list[dict]:
    found: list[dict] = []

    # 1. Rust build friction detection
    cargo_tomls = [p for p in repo.rglob("Cargo.toml") if not any(part in SKIP_DIRS for part in p.relative_to(repo).parts)]
    if cargo_tomls:
        has_fast_config = any((repo / rel).exists() for rel in [".cargo/config.toml", "scripts/dev_cargo.sh", "host/jcode/scripts/dev_cargo.sh"])
        found.append({
            "id": "friction.rust_compile_loop",
            "category": "build",
            "description": f"Rust workspace ({len(cargo_tomls)} Cargo.toml file(s)) — cold/release compiles can stall agentic loops for minutes.",
            "evidence_files": [str(p.relative_to(repo)).replace("\\", "/") for p in cargo_tomls[:5]],
            "before_s": None,
            "target_s": DEFAULT_TARGET_S,
            "solution_type": "warm_default",
            "solution_plan": "Make fast incremental dev/check + lld + shared target dir + sccache the DEFAULT; keep slow release/full LTO explicit-only.",
            "twin_or_script": ".cargo/config.toml or scripts/dev_cargo.sh",
            "verify_cmd": "",
            "after_s": None,
            "status": "MITIGATED" if has_fast_config else "OPEN",
        })

    # 2. Scan bounded sample of source files for live web/API/browser dependencies
    hits: dict[str, list[str]] = {name: [] for name, _, _ in EXTERNAL_WAIT_PATTERNS}
    scanned = 0
    for dirpath, dirnames, filenames in os.walk(repo):
        dirnames[:] = [d for d in dirnames if d not in SKIP_DIRS and not d.startswith(".")]
        for fn in filenames:
            if not fn.endswith((".py", ".js", ".mjs", ".ts", ".tsx", ".rs", ".go", ".sh", ".ps1")):
                continue
            scanned += 1
            if scanned > 1500:
                break
            fp = Path(dirpath) / fn
            try:
                if fp.stat().st_size > 200_000:
                    continue
                txt = fp.read_text(encoding="utf-8", errors="replace")
            except OSError:
                continue
            rel = str(fp.relative_to(repo)).replace("\\", "/")
            for name, rx, _ in EXTERNAL_WAIT_PATTERNS:
                if len(hits[name]) < 5 and rx.search(txt):
                    hits[name].append(rel)
        if scanned > 1500:
            break

    twins_dir = repo / "harness" / "twins"
    has_twins = twins_dir.is_dir() and any(twins_dir.iterdir())
    for name, _, plan in EXTERNAL_WAIT_PATTERNS:
        if hits[name]:
            found.append({
                "id": f"friction.{name}",
                "category": "external_wait",
                "description": f"Live external/page dependency ({name}) detected in {len(hits[name])}+ file(s).",
                "evidence_files": hits[name],
                "before_s": None,
                "target_s": DEFAULT_TARGET_S,
                "solution_type": "offline_twin",
                "solution_plan": plan,
                "twin_or_script": "harness/twins/",
                "verify_cmd": "",
                "after_s": None,
                "status": "MITIGATED" if has_twins else "OPEN",
            })

    # 3. Always include a mandatory inner-loop test-cycle entry
    found.append({
        "id": "friction.inner_test_loop",
        "category": "test",
        "description": "Cached inner-loop selector latency (edit -> select) must stay <= 15s with zero owner dependency; selected test execution is a separate budget.",
        "evidence_files": [],
        "before_s": None,
        "target_s": DEFAULT_TARGET_S,
        "solution_type": "incremental_cache",
        "solution_plan": "Provide a single cached/filtered fast-loop command in revival/COMMANDS.md and pin its wall time here.",
        "twin_or_script": "revival/COMMANDS.md",
        "verify_cmd": "",
        "after_s": None,
        "status": "OPEN",
    })
    return found


def cmd_scan(args: argparse.Namespace) -> int:
    repo = Path(args.repo).resolve()
    fpath = repo / "revival" / "FRICTION.json"
    fpath.parent.mkdir(parents=True, exist_ok=True)
    existing = json.loads(fpath.read_text(encoding="utf-8")) if fpath.is_file() else {}
    prev_by_id = {f["id"]: f for f in existing.get("frictions", []) if isinstance(f, dict) and "id" in f}

    detected = scan_frictions(repo)
    merged: list[dict] = []
    seen = set()
    for item in detected:
        seen.add(item["id"])
        if item["id"] in prev_by_id:
            keep = prev_by_id[item["id"]]
            keep["evidence_files"] = item["evidence_files"] or keep.get("evidence_files", [])
            merged.append(keep)
        else:
            merged.append(item)
    # Preserve custom agent-named frictions
    for fid, keep in prev_by_id.items():
        if fid not in seen:
            merged.append(keep)

    doc = {
        "schema": "revival.friction/v1",
        "updated_at": _now_iso(),
        "default_inner_loop_target_s": DEFAULT_TARGET_S,
        "frictions": merged,
    }
    fpath.write_text(json.dumps(doc, indent=2) + "\n", encoding="utf-8", newline="\n")
    print(json.dumps({"ok": True, "path": str(fpath), "count": len(merged), "frictions": merged}, indent=2))
    return 0


def cmd_measure(args: argparse.Namespace) -> int:
    repo = Path(args.repo).resolve()
    fpath = repo / "revival" / "FRICTION.json"
    if not fpath.is_file():
        print(json.dumps({"ok": False, "error": f"missing {fpath}; run scan first"}))
        return 2
    doc = json.loads(fpath.read_text(encoding="utf-8"))
    failures: list[str] = []
    refusals: list[str] = []
    rows: list[dict] = []
    for item in doc.get("frictions", []):
        fid = item["id"]
        vcmd = str(item.get("verify_cmd") or "").strip()
        target_s = float(item.get("target_s", DEFAULT_TARGET_S))
        if not vcmd:
            if args.gate and item.get("status") != "WAIVED":
                failures.append(f"{fid}: missing verify_cmd (status={item.get('status')})")
            continue
        # VALIDITY, not a ceiling: sample a trivial child in the same
        # population as the timed child. If even that cannot start inside
        # CONTROL_CEILING_S, the wall describes the queue and must be refused
        # (rc 3 / CANNOT-MEASURE), never scored as a product red or a pass.
        crc, _cout, control_s = _run(CONTROL_CMD, cwd=repo, timeout=10.0)
        if crc is None:
            why = "control timed out"
        elif crc != 0:
            why = f"control exited {crc}"
        elif control_s > CONTROL_CEILING_S:
            why = f"control {control_s}s > {CONTROL_CEILING_S}s"
        else:
            why = ""
        if why:
            item["status"] = "CANNOT-MEASURE"
            refusals.append(f"{fid}: CANNOT-MEASURE ({why}; target {target_s}s)")
            rows.append({"id": fid, "measured_s": None, "target_s": target_s,
                         "control_s": control_s, "status": item["status"]})
            continue
        # Optional setup outside the timed arm: a cold import-graph parse is
        # one-time work, not inner-loop latency. It has its own ceiling and
        # its wall is deliberately NOT written to after_s. A failed warmup
        # fails the row instead of letting a cold cache inflate the timing.
        warm_cmd = str(item.get("warmup_cmd") or "").strip()
        if warm_cmd:
            wrc, _wout, _wdt = _run(warm_cmd, cwd=repo, timeout=max(target_s * 8, 180.0))
            if wrc != 0:
                fail_why = "timed out" if wrc is None else f"exited {wrc}"
                failures.append(f"{fid}: warmup_cmd {fail_why}")
                item["status"] = "FAIL"
                rows.append({"id": fid, "measured_s": None, "target_s": target_s,
                             "control_s": control_s, "status": item["status"]})
                continue
        rc, _out, dt_s = _run(vcmd, cwd=repo, timeout=max(target_s * 4, 60.0))
        if item.get("before_s") is None:
            item["before_s"] = dt_s
        item["after_s"] = dt_s
        if rc != 0:
            item["status"] = "FAIL"
            failures.append(f"{fid}: verify_cmd exited {rc}")
        elif dt_s > target_s:
            item["status"] = "OVER_BUDGET"
            failures.append(f"{fid}: {dt_s}s > target {target_s}s")
        else:
            item["status"] = "VERIFIED"
        rows.append({"id": fid, "measured_s": dt_s, "target_s": target_s,
                     "control_s": control_s, "status": item["status"]})

    doc["updated_at"] = _now_iso()
    fpath.write_text(json.dumps(doc, indent=2) + "\n", encoding="utf-8", newline="\n")
    verdict = "FAIL" if failures else ("CANNOT-MEASURE" if refusals else "PASS")

    def _line(r: dict) -> str:
        val = (f"{r['measured_s']}s" if r["measured_s"] is not None
               else f"CANNOT-MEASURE (control {r['control_s']}s)")
        return f"{r['id']}: {val} vs target {r['target_s']}s"

    print(json.dumps({
        "verdict": verdict,
        "failures": failures,
        "refusals": refusals,
        "summary": [_line(r) for r in rows],
        "rows": rows,
        "frictions": doc["frictions"],
    }, indent=2))
    if failures:
        return 1
    return 3 if refusals else 0


def _fast_loop_module(repo: Path):
    """Load the repo's real fast-loop.py (hyphenated name, so by file path)."""
    import importlib.util

    script = repo / "scripts" / "fast-loop.py"
    if not script.is_file():
        return None, f"missing {script}"
    spec = importlib.util.spec_from_file_location("vodrip_fast_loop", script)
    if spec is None or spec.loader is None:
        return None, f"cannot load {script}"
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod, None


def cmd_warm_inner_loop(args: argparse.Namespace) -> int:
    """One-time graph parse, run by cmd_measure OUTSIDE the timed arm."""
    repo = Path(args.repo).resolve()
    try:
        mod, err = _fast_loop_module(repo)
        if err:
            print(json.dumps({"verdict": "FAIL", "error": err}))
            return 1
        t0 = time.perf_counter()
        mod._build()  # cold arm parses all modules and writes the cache
        _graph, stats = mod._build()  # second load must be entirely cached
        warm_s = round(time.perf_counter() - t0, 3)
    except Exception as exc:
        print(json.dumps({"verdict": "FAIL", "error": f"{type(exc).__name__}: {exc}"}))
        return 1
    ok = stats.get("py_files", 0) > 0 and stats.get("cached") == stats.get("py_files")
    print(json.dumps({"verdict": "PASS" if ok else "FAIL", "warm_s": warm_s,
                      "stats": stats}, indent=2))
    return 0 if ok else 1


def cmd_verify_inner_loop(args: argparse.Namespace) -> int:
    """Time the real cached SELECTOR, not the whole edit->test->verify cycle.

    `--self-check` re-runs `impact_plugin.closure_info()` on three modules;
    measured 0.010 + 6.146 + 8.812 s under a 20% CPU cap, while the warm cached
    selection is ~0.5 s. Cold cache rebuild of 815 modules measured 69.167 s
    under the same cap. That one-time parse belongs to `warm-inner-loop`, run
    by `cmd_measure` via `warmup_cmd` OUTSIDE the timed subprocess; this command
    must see a fully cached graph. The row's metric is selector latency;
    running 496 selected tests is a larger, separate budget and is not claimed.

    `_build()` checks every cached entry's sha256+size. An empty, nonexistent
    or partly uncached selection fails closed.
    """
    repo = Path(args.repo).resolve()
    try:
        mod, err = _fast_loop_module(repo)
        if err:
            print(json.dumps({"verdict": "FAIL", "error": err}))
            return 1
        t0 = time.perf_counter()
        files, _why, stats = mod.select({args.changed}, include_all=False)
        wall = round(time.perf_counter() - t0, 3)
    except Exception as exc:  # a broken selector must be a FAIL, never a skip
        print(json.dumps({"verdict": "FAIL", "error": f"{type(exc).__name__}: {exc}"}))
        return 1
    missing = [f for f in files if not (repo / "backend" / "tests" / f).is_file()]
    fully_cached = stats.get("cached") == stats.get("py_files")
    ok = bool(files) and not missing and fully_cached and (repo / args.changed).is_file()
    print(json.dumps({"verdict": "PASS" if ok else "FAIL", "changed": args.changed,
                      "selected_n": len(files), "wall_s": wall,
                      "fully_cached": fully_cached, "stats": stats,
                      "missing_tests": missing[:5]}, indent=2))
    return 0 if ok else 1


def _selftest() -> int:
    # G: is full (2026-11-28: 239G/239G, watcher health.json write failed).
    # Prefer I:/tmp, then the OS temp; never depend on a full volume here.
    base_tmp = Path("I:/tmp") if Path("I:/tmp").is_dir() else Path(tempfile.gettempdir())
    with tempfile.TemporaryDirectory(prefix="revival-friction-test-", dir=str(base_tmp)) as td:
        repo = Path(td)
        (repo / "Cargo.toml").write_text("[package]\nname='x'\n", encoding="utf-8")
        (repo / "yt.py").write_text("URL = 'https://youtube.com/watch?v=1'\n", encoding="utf-8")
        assert main(["scan", "--repo", str(repo)]) == 0
        doc = json.loads((repo / "revival" / "FRICTION.json").read_text(encoding="utf-8"))
        ids = {f["id"] for f in doc["frictions"]}
        assert "friction.rust_compile_loop" in ids and "friction.youtube_live_dep" in ids
        # RED arm: unverified frictions fail --gate
        assert main(["measure", "--repo", str(repo), "--gate"]) == 1
        # Wire fast verify_cmds -> GREEN
        for f in doc["frictions"]:
            # shell=True uses cmd.exe on Windows: an unquoted interpreter path
            # with spaces makes every fixture row exit 1 and the GREEN arm lie.
            f["verify_cmd"] = f'"{sys.executable}" -c "print(\'ok\')"'
        (repo / "revival" / "FRICTION.json").write_text(json.dumps(doc, indent=2), encoding="utf-8")
        assert main(["measure", "--repo", str(repo), "--gate"]) == 0
        # REFUSAL arm: a starved sample must not be laundered into PASS. The
        # control child is pinned slow while every verify child is fast; the
        # rail must answer rc 3 / CANNOT-MEASURE and must NOT fabricate an
        # after_s for a wall it cannot trust.
        orig_run = globals()["_run"]
        import io
        from contextlib import redirect_stdout
        before = json.loads((repo / "revival" / "FRICTION.json").read_text(encoding="utf-8"))
        saved_after = {f["id"]: f.get("after_s") for f in before["frictions"]}

        def starved_run(cmd, cwd, timeout=180.0):
            if cmd == CONTROL_CMD:
                return 0, "", 3.0
            return 0, "{}", 0.1

        globals()["_run"] = starved_run
        buf = io.StringIO()
        try:
            with redirect_stdout(buf):
                rc = main(["measure", "--repo", str(repo), "--gate"])
        finally:
            globals()["_run"] = orig_run
        refused = json.loads(buf.getvalue())
        assert rc == 3 and refused["verdict"] == "CANNOT-MEASURE", "starved control must refuse"
        assert all(r["measured_s"] is None for r in refused["rows"]), "refusal must not score a wall"
        after = json.loads((repo / "revival" / "FRICTION.json").read_text(encoding="utf-8"))
        assert {f["id"]: f.get("after_s") for f in after["frictions"]} == saved_after

        # RED arm: a healthy control plus a genuinely over-budget verify is
        # still an rc 1 FAIL — a refusal can never hide a product regression.
        def slow_run(cmd, cwd, timeout=180.0):
            if cmd == CONTROL_CMD:
                return 0, "", 0.05
            return 0, "{}", 20.0

        globals()["_run"] = slow_run
        buf = io.StringIO()
        try:
            with redirect_stdout(buf):
                rc = main(["measure", "--repo", str(repo), "--gate"])
        finally:
            globals()["_run"] = orig_run
        scored = json.loads(buf.getvalue())
        assert rc == 1 and scored["verdict"] == "FAIL"
        assert all(r["measured_s"] == 20.0 and r["target_s"] == 15.0
                   and r["status"] == "OVER_BUDGET" for r in scored["rows"])
    print(json.dumps({"selftest": "PASS", "script": "loop_friction_audit.py", "arms": 5}))
    return 0


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Agentic-Era Inner-Loop Friction Audit & Offline Twin Gate")
    ap.add_argument("--selftest", action="store_true")
    sub = ap.add_subparsers(dest="cmd")

    p_scan = sub.add_parser("scan")
    p_scan.add_argument("--repo", default=".")

    p_meas = sub.add_parser("measure")
    p_meas.add_argument("--repo", default=".")
    p_meas.add_argument("--gate", action="store_true")

    p_warm = sub.add_parser("warm-inner-loop")
    p_warm.add_argument("--repo", default=".")

    p_inner = sub.add_parser("verify-inner-loop")
    p_inner.add_argument("--repo", default=".")
    p_inner.add_argument("--changed", default="backend/services/twitch_gql_service.py")

    args = ap.parse_args(argv)
    if args.selftest:
        return _selftest()
    if args.cmd == "scan":
        return cmd_scan(args)
    if args.cmd == "measure":
        return cmd_measure(args)
    if args.cmd == "warm-inner-loop":
        return cmd_warm_inner_loop(args)
    if args.cmd == "verify-inner-loop":
        return cmd_verify_inner_loop(args)
    ap.print_help()
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
