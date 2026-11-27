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
        "description": "Primary edit -> test -> verify inner loop must run incrementally/cached in <= 15s with zero owner dependency.",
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
    failures = []
    for item in doc.get("frictions", []):
        fid = item["id"]
        vcmd = str(item.get("verify_cmd") or "").strip()
        target_s = float(item.get("target_s", DEFAULT_TARGET_S))
        if not vcmd:
            if args.gate and item.get("status") != "WAIVED":
                failures.append(f"{fid}: missing verify_cmd (status={item.get('status')})")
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

    doc["updated_at"] = _now_iso()
    fpath.write_text(json.dumps(doc, indent=2) + "\n", encoding="utf-8", newline="\n")
    print(json.dumps({
        "verdict": "PASS" if not failures else "FAIL",
        "failures": failures,
        "frictions": doc["frictions"],
    }, indent=2))
    return 0 if not failures else 1


def _selftest() -> int:
    base_tmp = Path("G:/Temp") if (os.name == "nt" and Path("G:/Temp").exists()) else Path(tempfile.gettempdir())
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
            f["verify_cmd"] = f"{sys.executable} -c \"print('ok')\""
        (repo / "revival" / "FRICTION.json").write_text(json.dumps(doc, indent=2), encoding="utf-8")
        assert main(["measure", "--repo", str(repo), "--gate"]) == 0
    print(json.dumps({"selftest": "PASS", "script": "loop_friction_audit.py", "arms": 3}))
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

    args = ap.parse_args(argv)
    if args.selftest:
        return _selftest()
    if args.cmd == "scan":
        return cmd_scan(args)
    if args.cmd == "measure":
        return cmd_measure(args)
    ap.print_help()
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
