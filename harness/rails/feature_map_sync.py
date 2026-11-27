# Vendored 2026-11-26 from C:/Users/Administrador/.agents/skills/project-revival/scripts/feature_map_sync.py
# Unchanged except this header: the gate must run on a fresh checkout / GitHub runner.
# SINGLE SOURCE: this repo copy; revival-gate resolves it first.
# The upstream copy is a local convenience, never a second source for the gate.
# Stdlib only; --selftest included at the bottom of this file.
# Change harness/rails/feature_map_sync.py here, then re-vendor upstream; never edit both.
#!/usr/bin/env python3
"""Gate-linked Git + Commit Macro Feature Analyzer & AGENTS.md Workflow Syncer.

Analyzes tracked git files, commit history, and entrypoints to build/update:
  - features/features.json  (machine-readable macro feature inventory)
  - features/INDEX.md       (human + agent macro guide: how it works, interlinks, inputs/outputs)
  - AGENTS.md               (synced Universal Problem-Handling Workflow + Macro Feature Map block)

Preserves human/agent-authored macro descriptions (`how_it_works`, `inputs`,
`outputs`, `interlinks`, `verify_cmd`, `metrics`) on re-runs while keeping file
lists, commit counts, and new/deleted modules mechanically up to date.

Link into ANY project gate with `--gate`:
  python feature_map_sync.py --repo <ROOT> --gate
  rc 0 = clean & synced; rc 1 = undocumented/drifted features or missing AGENTS.md blocks.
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
from collections import Counter, defaultdict
from pathlib import Path

CREATE_NO_WINDOW = 0x08000000

CODE_EXTS = {
    ".py", ".js", ".mjs", ".cjs", ".ts", ".tsx", ".jsx", ".rs", ".go",
    ".java", ".kt", ".cs", ".cpp", ".c", ".h", ".hpp", ".rb", ".php",
    ".swift", ".sh", ".ps1", ".html", ".css", ".sql",
}
NON_FEATURE_ROOTS = {
    ".git", ".github", ".agents", ".omp", ".claude", ".gemini", ".vscode",
    "docs", "doc", "tests", "test", "__tests__", "spec", "fixtures", "revival",
    "features", "benchmarks", "harness", "node_modules", "dist", "build", "target",
}

WF_START = "<!-- REVIVAL:WORKFLOW:START -->"
WF_END = "<!-- REVIVAL:WORKFLOW:END -->"
FEAT_START = "<!-- REVIVAL:FEATURES:START -->"
FEAT_END = "<!-- REVIVAL:FEATURES:END -->"

UNIVERSAL_WORKFLOW_MD = """<!-- REVIVAL:WORKFLOW:START -->
## Universal Problem-Handling Workflow (All Models: Small -> Frontier)

Follow this exact decision tree on **every** user message before touching code:

1. **Classify the Request First (pick ONE primary type):**
   - **Question / Explanation** (*"how does X work?", "why did Y happen?"*) -> Read `features/INDEX.md` first, then jump directly to the named owning `file:line`. Never scan the whole repo blindly.
   - **Proposal / Design / Trade-off** -> Read `features/INDEX.md` + `benchmarks/budgets.json` + `benchmarks/sliders.json`. State current behavior, target shape, blast radius, and metric impact before writing code.
   - **Bug / Defect / Regression** -> Check `features/INDEX.md` (inputs/outputs & interlinks) + `harness/angulos.tsv` + `codeintel trace` / runtime logs. Reproduce with a failing RED test or offline twin in `harness/twins/` **before** editing.
   - **Feature / Improvement** -> Check `features/INDEX.md` + `revival/COMMANDS.md` + `benchmarks/budgets.json`. Plan the smallest vertical slice (`<=400` LOC), isolate in a git worktree, wire into real entrypoints (zero unwired ghosts).
   - **Performance / Slow Loop / Refactor** -> Run `codeintel health` + `codeintel trace` + `benchmarks/budgets.json` + `revival/FRICTION.json`. Measure BEFORE on the real target, optimize, prove AFTER on the same instrument.

2. **Mandatory Fast-Lookup Order (Save Tokens, Prevent Drift):**
   1. `features/INDEX.md` — macro architecture, inputs, outputs, and feature interlinks.
   2. `revival/COMMANDS.md` — verified build, fast-test (`<15s`), offline twin, and gate commands.
   3. `benchmarks/budgets.json` — required metrics & ceilings (basic -> E2E) that MUST NOT regress.
   4. `harness/angulos.tsv` & `harness/twins/` — falsifiers and offline replayable twins.
   5. `revival/GOAL.json` & `revival/MILESTONES.json` — durable multi-day goal and active wave.

3. **Execution & Landing Contract (Non-Negotiable):**
   - Never guess runtime behavior from reading code alone; prove with a runnable command + RED/GREEN arm.
   - Work in an isolated git worktree for non-trivial edits; snapshot with `git_checkpoint.py` before drastic refactors.
   - Run the project gate (which runs **metric budgets**, **blast-radius checks**, and **`feature_map_sync.py --gate`**) before claiming done.
   - Never leave `AGENTS.md` or `features/INDEX.md` stale after adding/renaming a macro feature.
<!-- REVIVAL:WORKFLOW:END -->"""


def _now_iso() -> str:
    return datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _git(repo: Path, args: list[str], timeout: float = 45.0) -> subprocess.CompletedProcess[str]:
    kw: dict = {
        "cwd": str(repo),
        "capture_output": True,
        "text": True,
        "encoding": "utf-8",
        "errors": "replace",
        "timeout": timeout,
    }
    if os.name == "nt":
        kw["creationflags"] = CREATE_NO_WINDOW
    # fail-fast-ok: transport wrapper forwards the caller's timeout=; it cannot invent one
    return subprocess.run(["git", *args], **kw)  # impl-gate: allow-SUBPROCESS-NO-CONSOLE, allow-SUBPROCESS-NO-TIMEOUT - `kw` above carries timeout= and CREATE_NO_WINDOW on nt


def _tracked_files(repo: Path) -> list[str]:
    p = _git(repo, ["ls-files"])
    if p.returncode != 0:
        raise RuntimeError(f"git ls-files failed in {repo}: {p.stderr.strip()}")
    return [f.replace("\\", "/") for f in p.stdout.splitlines() if f.strip()]


def _commit_activity(repo: Path, max_commits: int = 200) -> tuple[Counter, dict[str, list[str]]]:
    p = _git(repo, ["log", f"-n{max_commits}", "--name-only", "--pretty=format:COMMIT:%s"])
    file_hits: Counter = Counter()
    file_subjects: dict[str, list[str]] = defaultdict(list)
    cur_subj = ""
    if p.returncode != 0:
        return file_hits, file_subjects
    for line in p.stdout.splitlines():
        if line.startswith("COMMIT:"):
            cur_subj = line[len("COMMIT:"):].strip()
        elif line.strip():
            f = line.strip().replace("\\", "/")
            file_hits[f] += 1
            if cur_subj and len(file_subjects[f]) < 5 and cur_subj not in file_subjects[f]:
                file_subjects[f].append(cur_subj)
    return file_hits, file_subjects


def _feature_bucket(rel_path: str) -> str | None:
    parts = [p for p in rel_path.split("/") if p]
    if not parts:
        return None
    ext = Path(rel_path).suffix.lower()
    if ext not in CODE_EXTS:
        return None
    top = parts[0]
    if top in NON_FEATURE_ROOTS or top.startswith("."):
        return None
    # If files live under a generic container (src/, app/, crates/, packages/, lib/, watcher/),
    # group by second segment when it is a directory, else by the top container.
    if len(parts) >= 3 and top in {"src", "app", "crates", "packages", "apps", "lib", "pkg", "host"}:
        return f"{top}/{parts[1]}"
    if len(parts) == 1:
        return "root-entrypoints"
    return top


def _detect_io_hints(repo: Path, files: list[str]) -> tuple[list[str], list[str]]:
    inputs: set[str] = set()
    outputs: set[str] = set()
    for rel in files[:25]:  # impl-gate: allow-SILENT-TRUNCATION — module-root inference samples 25 files by design; it infers a root, it does not census
        fp = repo / rel
        if not fp.is_file() or fp.stat().st_size > 250_000:
            continue
        try:
            txt = fp.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        if re.search(r"argparse|click\.command|clap::|yargs|commander|process\.argv|sys\.argv", txt):
            inputs.add("CLI args / stdin")
        if re.search(r"@(?:app|router)\.(?:get|post|put|delete)|app\.(?:get|post)|http\.createServer|FastAPI|axum::", txt):
            inputs.add("HTTP / API requests")
            outputs.add("HTTP / JSON responses")
        if re.search(r"os\.environ|process\.env|std::env::var", txt):
            inputs.add("Environment variables / config")
        if re.search(r"ipcMain\.handle|WebSocket|socketio|postMessage", txt):
            inputs.add("IPC / WebSocket events")
            outputs.add("IPC / UI state updates")
        if re.search(r"sqlite3|CREATE TABLE|write_text|writeFileSync|json\.dump", txt):
            outputs.add("Persisted files / DB state")
        if re.search(r"print\(|console\.log|click\.echo|stdout\.write", txt):
            outputs.add("Structured stdout / logs")
    return sorted(inputs) or ["Caller arguments / internal API"], sorted(outputs) or ["Return values / side effects"]


def _detect_interlinks(bucket_files: dict[str, list[str]], repo: Path) -> dict[str, list[str]]:
    names = list(bucket_files.keys())
    short_map = {b: b.split("/")[-1] for b in names}
    links: dict[str, list[str]] = {}
    for b, files in bucket_files.items():
        found: set[str] = set()
        for rel in files[:20]:  # impl-gate: allow-SILENT-TRUNCATION — owner inference samples 20 files per bucket; the score is a ranking, not a census
            fp = repo / rel
            if not fp.is_file() or fp.stat().st_size > 250_000:
                continue
            try:
                txt = fp.read_text(encoding="utf-8", errors="replace")
            except OSError:
                continue
            for other in names:
                if other == b:
                    continue
                token = short_map[other]
                if len(token) >= 3 and re.search(rf"\b{re.escape(token)}\b", txt):
                    found.add(other)
        links[b] = sorted(found)
    return links


def build_feature_map(repo: Path, existing: dict | None = None) -> dict:
    tracked = _tracked_files(repo)
    file_hits, file_subjects = _commit_activity(repo)

    buckets: dict[str, list[str]] = defaultdict(list)
    for rel in tracked:
        b = _feature_bucket(rel)
        if b:
            buckets[b].append(rel)

    interlinks = _detect_interlinks(buckets, repo)
    prev_by_id = {f["id"]: f for f in (existing or {}).get("features", []) if isinstance(f, dict) and "id" in f}

    features = []
    for fid in sorted(buckets.keys()):
        files = sorted(buckets[fid])
        commits = sum(file_hits[f] for f in files)
        recent_msgs = []
        for f in sorted(files, key=lambda x: -file_hits[x])[:5]:  # impl-gate: allow-SILENT-TRUNCATION — top-5 subjects is the whole point of the ranking, not an omitted remainder
            for s in file_subjects.get(f, []):
                if s not in recent_msgs:
                    recent_msgs.append(s)
                if len(recent_msgs) >= 4:
                    break
        auto_in, auto_out = _detect_io_hints(repo, files)
        prev = prev_by_id.get(fid, {})

        # Preserve curated fields; auto-fill sensible non-empty baseline when first discovered
        how = prev.get("how_it_works") or (
            f"Macro subsystem owning {len(files)} tracked code file(s) under `{fid}`"
            + (f"; recent evolution: {recent_msgs[0]}" if recent_msgs else ".")
        )
        entry = {
            "id": fid,
            "name": prev.get("name") or fid.replace("/", " / ").replace("-", " ").replace("_", " ").title(),
            "status": prev.get("status") or "active",
            "files": files,
            "file_count": len(files),
            "recent_commit_touches": commits,
            "recent_commit_subjects": recent_msgs,
            "how_it_works": how,
            "inputs": prev.get("inputs") or auto_in,
            "outputs": prev.get("outputs") or auto_out,
            "interlinks": prev.get("interlinks") if prev.get("interlinks") is not None else interlinks.get(fid, []),
            "verify_cmd": prev.get("verify_cmd") or "",
            "metric_ids": prev.get("metric_ids") or [],
            "curated": bool(prev.get("curated", False)),
        }
        # A SYNCER THAT DELETES A FIELD IS A DATA LOSS (measured 2026-11-26 in
        # H:/sotto: every curated `summary` vanished on the next run). Any key
        # the previous entry carried that the canonical dict does not know is
        # carried forward, so curation survives a re-sync.
        for k, v in prev.items():
            if k not in entry and k not in ("files", "file_count",
                                            "recent_commit_touches",
                                            "recent_commit_subjects"):
                entry[k] = v
        features.append(entry)

    head = _git(repo, ["rev-parse", "--short", "HEAD"]).stdout.strip()
    return {
        "schema": "revival.features/v1",
        "repo": repo.name,
        "git_head": head,
        "generated_at": _now_iso(),
        "total_tracked_files": len(tracked),
        "feature_count": len(features),
        "features": features,
    }


def render_index_md(doc: dict) -> str:
    lines = [
        f"# Macro Feature Architecture — {doc['repo']}",
        "",
        f"> Auto-synced from Git (`{doc['git_head']}`) at `{doc['generated_at']}` by `feature_map_sync.py`.",
        "> Refine `how_it_works`, `inputs`, `outputs`, `interlinks`, `verify_cmd`, and `metric_ids` in `features/features.json` (set `\"curated\": true`) — re-syncs preserve curated contracts while keeping file lists & commits live.",
        "",
        "## 1. Macro Feature Matrix",
        "",
        "| Feature | Files | Commits | Inputs | Outputs | Interlinks | How It Works |",
        "|---|---:|---:|---|---|---|---|",
    ]
    for f in doc["features"]:
        ins = "; ".join(f["inputs"][:3])
        outs = "; ".join(f["outputs"][:3])
        links = ", ".join(f["interlinks"][:4]) or "-"
        how = f["how_it_works"].replace("|", "/").replace("\n", " ")[:140]
        lines.append(f"| `{f['id']}` | {f['file_count']} | {f['recent_commit_touches']} | {ins} | {outs} | {links} | {how} |")

    lines += ["", "## 2. Subsystem Interconnection Graph", "", "```mermaid", "flowchart LR"]
    edge_count = 0
    for f in doc["features"]:
        src = re.sub(r"[^a-zA-Z0-9_]", "_", f["id"])
        lines.append(f'  {src}["{f["id"]} ({f["file_count"]} files)"]')
    for f in doc["features"]:
        src = re.sub(r"[^a-zA-Z0-9_]", "_", f["id"])
        for dst_id in f["interlinks"][:6]:
            dst = re.sub(r"[^a-zA-Z0-9_]", "_", dst_id)
            lines.append(f"  {src} --> {dst}")
            edge_count += 1
    if edge_count == 0 and doc["features"]:
        lines.append("  %% Add explicit interlinks in features/features.json")
    lines += ["```", "", "## 3. Per-Feature Contracts", ""]
    for f in doc["features"]:
        lines += [
            f"### `{f['id']}` — {f['name']}",
            f"- **How it works:** {f['how_it_works']}",
            f"- **Inputs:** {', '.join(f['inputs'])}",
            f"- **Outputs:** {', '.join(f['outputs'])}",
            f"- **Interlinks:** {', '.join(f['interlinks']) or 'none detected'}",
            f"- **Verify command:** `{f['verify_cmd'] or 'UNSET — bind in features/features.json'}`",
            f"- **Metric budgets:** {', '.join(f['metric_ids']) or 'UNSET — bind in benchmarks/budgets.json'}",
            f"- **Key files ({f['file_count']}):** {', '.join('`' + x + '`' for x in f['files'][:12])}" + (" ..." if len(f["files"]) > 12 else ""),  # impl-gate: allow-SILENT-TRUNCATION — the line declares its own remainder: it appends ' ...' when len > 12
            "",
        ]
    return "\n".join(lines).rstrip() + "\n"


def render_agents_feature_block(doc: dict) -> str:
    lines = [
        FEAT_START,
        "## Macro Feature Map (Gate-Synced — Details in `features/INDEX.md`)",
        "",
        "| Feature | Files | Inputs -> Outputs | Interlinks |",
        "|---|---:|---|---|",
    ]
    for f in doc["features"][:20]:
        io_str = f"{', '.join(f['inputs'][:2])} -> {', '.join(f['outputs'][:2])}"
        links = ", ".join(f["interlinks"][:3]) or "-"
        lines.append(f"| `{f['id']}` | {f['file_count']} | {io_str} | {links} |")
    if len(doc["features"]) > 20:
        lines.append(f"| *+{len(doc['features']) - 20} more* | — | See `features/INDEX.md` | — |")
    lines += [
        "",
        "Full macro contracts, verify commands, and file ownership live in `features/INDEX.md` and `features/features.json` (enforced on every gate by `feature_map_sync.py --gate`).",
        FEAT_END,
    ]
    return "\n".join(lines)


def _upsert_block(text: str, start_marker: str, end_marker: str, block: str) -> str:
    pattern = re.compile(re.escape(start_marker) + r"[\s\S]*?" + re.escape(end_marker))
    if pattern.search(text):
        return pattern.sub(lambda _m: block, text, count=1)
    sep = "\n\n" if text.strip() else ""
    return text.rstrip() + sep + block + "\n"


def sync_agents_md(repo: Path, doc: dict) -> bool:
    agents_path = repo / "AGENTS.md"
    old = agents_path.read_text(encoding="utf-8", errors="replace") if agents_path.exists() else f"# {repo.name} — Agent Guide\n"
    updated = _upsert_block(old, WF_START, WF_END, UNIVERSAL_WORKFLOW_MD)
    updated = _upsert_block(updated, FEAT_START, FEAT_END, render_agents_feature_block(doc))
    if updated != old:
        agents_path.write_text(updated, encoding="utf-8", newline="\n")
        return True
    return False


def gate_check(repo: Path) -> tuple[bool, list[str]]:
    problems: list[str] = []
    fjson = repo / "features" / "features.json"
    findex = repo / "features" / "INDEX.md"
    agents = repo / "AGENTS.md"

    if not fjson.is_file():
        problems.append("missing features/features.json (run feature_map_sync.py)")
        return False, problems
    if not findex.is_file():
        problems.append("missing features/INDEX.md")

    stored = json.loads(fjson.read_text(encoding="utf-8"))
    fresh = build_feature_map(repo, stored)

    stored_files = {f["id"]: set(f.get("files", [])) for f in stored.get("features", [])}
    fresh_files = {f["id"]: set(f.get("files", [])) for f in fresh.get("features", [])}

    for fid in sorted(set(fresh_files) - set(stored_files)):
        problems.append(f"new macro feature '{fid}' not in features/features.json")
    for fid in sorted(set(stored_files) - set(fresh_files)):
        problems.append(f"stale macro feature '{fid}' no longer has tracked code files")
    for fid in sorted(set(fresh_files) & set(stored_files)):
        added = sorted(fresh_files[fid] - stored_files[fid])
        removed = sorted(stored_files[fid] - fresh_files[fid])
        if added:
            problems.append(f"feature '{fid}' has {len(added)} unmapped file(s): {added[:3]}")
        if removed:
            problems.append(f"feature '{fid}' lists {len(removed)} deleted file(s): {removed[:3]}")

    for f in stored.get("features", []):
        if not str(f.get("how_it_works") or "").strip():
            problems.append(f"feature '{f.get('id')}' missing how_it_works")
        if not f.get("inputs") or not f.get("outputs"):
            problems.append(f"feature '{f.get('id')}' missing inputs or outputs")

    if not agents.is_file():
        problems.append("missing AGENTS.md")
    else:
        atxt = agents.read_text(encoding="utf-8", errors="replace")
        if WF_START not in atxt or WF_END not in atxt:
            problems.append("AGENTS.md missing synced Universal Problem-Handling Workflow block")
        if FEAT_START not in atxt or FEAT_END not in atxt:
            problems.append("AGENTS.md missing synced Macro Feature Map block")

    return len(problems) == 0, problems


def _selftest() -> int:
    base_tmp = Path("G:/Temp") if (os.name == "nt" and Path("G:/Temp").exists()) else Path(tempfile.gettempdir())
    with tempfile.TemporaryDirectory(prefix="revival-featmap-test-", dir=str(base_tmp)) as td:
        repo = Path(td) / "demo"
        repo.mkdir()
        _git(repo, ["init", "-b", "main"])
        _git(repo, ["config", "user.email", "t@local"])
        _git(repo, ["config", "user.name", "T"])
        (repo / "src" / "ingest").mkdir(parents=True)
        (repo / "src" / "query").mkdir(parents=True)
        (repo / "src" / "ingest" / "loader.py").write_text("import os\ndef load(): return os.environ.get('X')\n", encoding="utf-8")
        (repo / "src" / "query" / "search.py").write_text("from ingest import loader\ndef run(): print(loader.load())\n", encoding="utf-8")
        _git(repo, ["add", "."])
        _git(repo, ["commit", "-m", "feat: add ingest and query"])

        # 1. Sync
        rc = main(["--repo", str(repo)])
        assert rc == 0
        assert (repo / "features" / "features.json").is_file()
        assert (repo / "features" / "INDEX.md").is_file()
        assert WF_START in (repo / "AGENTS.md").read_text(encoding="utf-8")

        # 2. Gate passes when synced
        rc_ok = main(["--repo", str(repo), "--gate"])
        assert rc_ok == 0

        # 3. RED arm: add new tracked feature without re-syncing -> gate MUST fail (rc 1)
        (repo / "src" / "billing").mkdir(parents=True)
        (repo / "src" / "billing" / "pay.py").write_text("def charge(): return True\n", encoding="utf-8")
        _git(repo, ["add", "src/billing/pay.py"])
        _git(repo, ["commit", "-m", "feat: billing"])
        rc_red = main(["--repo", str(repo), "--gate"])
        assert rc_red == 1, f"expected gate RED (1) on unmapped feature, got {rc_red}"

    print(json.dumps({"selftest": "PASS", "script": "feature_map_sync.py", "arms": 3}))
    return 0


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Gate-linked Git/Commit Macro Feature Analyzer & AGENTS.md Syncer")
    ap.add_argument("--repo", default=".")
    ap.add_argument("--gate", action="store_true", help="Fail (rc 1) if feature map or AGENTS.md drifted")
    ap.add_argument("--no-agents", action="store_true", help="Skip updating AGENTS.md")
    ap.add_argument("--selftest", action="store_true")
    args = ap.parse_args(argv)

    if args.selftest:
        return _selftest()

    repo = Path(args.repo).resolve()
    if args.gate:
        ok, problems = gate_check(repo)
        print(json.dumps({"verdict": "PASS" if ok else "FAIL", "problems": problems}, indent=2))
        return 0 if ok else 1

    fdir = repo / "features"
    fdir.mkdir(parents=True, exist_ok=True)
    fjson = fdir / "features.json"
    existing = json.loads(fjson.read_text(encoding="utf-8")) if fjson.is_file() else None
    doc = build_feature_map(repo, existing)
    fjson.write_text(json.dumps(doc, indent=2) + "\n", encoding="utf-8", newline="\n")
    (fdir / "INDEX.md").write_text(render_index_md(doc), encoding="utf-8", newline="\n")
    agents_updated = False if args.no_agents else sync_agents_md(repo, doc)
    print(json.dumps({
        "verdict": "SYNCED",
        "repo": str(repo),
        "feature_count": doc["feature_count"],
        "features_json": str(fjson),
        "index_md": str(fdir / "INDEX.md"),
        "agents_md_updated": agents_updated,
    }, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
