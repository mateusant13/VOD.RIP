# Vendored 2026-11-26 from C:/Users/Administrador/.agents/skills/project-revival/scripts/benchmark_history.py
# Local fixes 2026-11-28 (budget rails): process-tree kill at the declared timeout
# and a tracked subsystem population twin (gitignored state/preview-timing.jsonl
# cannot gate a fresh checkout). Re-vendor these into upstream from this copy.
# SINGLE SOURCE: this repo copy; revival-gate resolves it first.
# The upstream copy is a local convenience, never a second source for the gate.
# Stdlib only; --selftest included at the bottom of this file.
# Change harness/rails/benchmark_history.py here, then re-vendor upstream; never edit both.
# INTEGRITY 2026-12-02: a baseline is selected PER TIER (never "the first
# baseline row"), every row carries a denominator, a multi-sample value is the
# declared p50 (never a min), a delta past regression_tolerance_pct is REGRESSED
# even without --gate, and a gate run with metrics_compared=0 refuses as
# NOT-RUN-NO-BASELINE. `verify-history` re-audits the ledger for those defects,
# for ceiling drift between budgets.json and history, and for an unfailable
# ceiling (>= a metric's contract_cap).
#!/usr/bin/env python3
"""Before/After Benchmark, Per-I/O Metric Budgets, Blast-Radius Gate, & History Ledger.

Ensures every relevant input and output (basic -> subsystem -> E2E) has a declared
metric & budget ceiling in `benchmarks/budgets.json`, records immutable before/wave/after
snapshots in `benchmarks/history.jsonl`, and blocks regressions in `--gate` mode.
"""
from __future__ import annotations

import argparse
import contextlib
import datetime
import io
import json
import os
import re
import signal
import statistics
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

CREATE_NO_WINDOW = 0x08000000
DEMOTED_PRIORITY_CLASS = 0x00004000
BUDGET_TWIN = "harness/twins/budget-subsystem.json"
SELECTION_RULE = "p50"

STARTER_BUDGETS = {
    "schema": "revival.budgets/v1",
    "regression_tolerance_pct": 10.0,
    "metrics": [
        {
            "id": "basic.import_or_boot_ms",
            "tier": "basic",
            "input_desc": "cold process startup / primary module import",
            "output_desc": "ready exit 0",
            "metric_name": "wall_ms",
            "unit": "ms",
            "direction": "lower_is_better",
            "ceiling": 3000.0,
            "command": "",
            "parse_mode": "wall_ms",
            "parse_pattern": "",
            "owner_paths": [],
            "blast_radius_callers": [],
            "red_arm_cmd": "",
            "note": "Replace empty command with project's real startup/basic I/O probe.",
        }
    ],
}


def _now_iso() -> str:
    return datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _kill_tree(pid: int) -> None:
    """Kill the timed-out process AND its descendants (Windows taskkill /T /F)."""
    if os.name == "nt":
        try:
            subprocess.run(["taskkill", "/T", "/F", "/PID", str(pid)],
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                           creationflags=CREATE_NO_WINDOW, timeout=10)
        except (OSError, subprocess.TimeoutExpired):
            pass
    else:
        try:
            os.killpg(os.getpgid(pid), signal.SIGKILL)
        except OSError:
            try:
                os.kill(pid, signal.SIGKILL)
            except OSError:
                pass


def _run(cmd: str | list[str], cwd: Path, *, shell: bool = True, timeout: float = 120.0) -> tuple[int | None, str, float]:
    # subprocess.run(timeout=...) kills only the shell it spawned. On Windows a
    # shell=True command leaves the real probe alive holding the inherited stdout
    # pipe, so communicate() waits for the ORPHAN and the declared 60 s ceiling
    # measured 109 556 ms in the real gate (2026-11-28, budgets:basic). Own the
    # process, drain the pipe on a daemon thread, and kill the whole tree at the
    # declared deadline: TIMEOUT must name the ceiling, not the orphan's lifetime.
    # The console flag sits on the CALL, not in a kwargs bag: a gate reading this
    # line must see the no-window flag instead of trusting a variable's name.
    flags = CREATE_NO_WINDOW | DEMOTED_PRIORITY_CLASS if os.name == "nt" else 0
    t0 = time.perf_counter()
    proc = subprocess.Popen(
        cmd, cwd=str(cwd), stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
        text=True, encoding="utf-8", errors="replace", shell=shell,
        creationflags=flags, start_new_session=(os.name != "nt"),
    )
    chunks: list[str] = []

    def _drain() -> None:
        if proc.stdout is None:
            return
        try:
            for chunk in iter(lambda: proc.stdout.read(4096), ""):
                chunks.append(chunk)
        except (OSError, ValueError):
            pass

    reader = threading.Thread(target=_drain, daemon=True)
    reader.start()
    try:
        proc.wait(timeout=timeout)
        reader.join(timeout=2.0)
        return proc.returncode, "".join(chunks), round((time.perf_counter() - t0) * 1000.0, 2)
    except subprocess.TimeoutExpired:
        _kill_tree(proc.pid)
        try:
            proc.wait(timeout=3.0)
        except subprocess.TimeoutExpired:
            pass
        reader.join(timeout=1.0)
        return None, "".join(chunks), round((time.perf_counter() - t0) * 1000.0, 2)


def _git_head(repo: Path) -> str:
    rc, out, _ = _run(["git", "rev-parse", "--short", "HEAD"], cwd=repo, shell=False, timeout=15.0)
    return out.strip() if rc == 0 else "no-git"


def _changed_files(repo: Path, base: str) -> list[str]:
    rc, out, _ = _run(["git", "diff", "--name-only", base], cwd=repo, shell=False, timeout=20.0)
    if rc != 0:
        return []
    return [l.strip().replace("\\", "/") for l in out.splitlines() if l.strip()]


def _extract_value(spec: dict, out: str, wall_ms: float) -> float | None:
    mode = str(spec.get("parse_mode") or "wall_ms")
    if mode == "wall_ms":
        return wall_ms
    if mode == "json_key":
        key_path = str(spec.get("parse_pattern") or "").strip()
        try:
            data = json.loads(out)
            cur = data
            for part in key_path.split("."):
                if not part:
                    continue
                cur = cur[int(part)] if isinstance(cur, list) else cur[part]
            return float(cur)
        except (ValueError, TypeError, KeyError, IndexError):
            return None
    if mode == "regex":
        pat = str(spec.get("parse_pattern") or "")
        m = re.search(pat, out)
        if m:
            try:
                return float(m.group(1) if m.groups() else m.group(0))
            except ValueError:
                return None
        return None
    return wall_ms


def _null_reason(spec: dict, out: str) -> str:
    """WHY a null-valued metric carries no number: the instrument's own words.

    MEASURED 2026-11-27: `scripts/budget-probe.py` emits
    `"playlist_serve_p95_ms": null` beside `latency_refused: true` and
    `latency_refused_reason: "box at 64% CPU (ceiling 25%); ... re-read in a quiet
    window"`, and this rail folded that to `parse failed` -- which names the WRONG
    cause (nothing failed to parse) and hides the instrument's verdict.
    """
    key = str(spec.get("parse_pattern") or "").strip()
    try:
        data = json.loads(out)
    except (ValueError, TypeError):
        return "parse failed: no JSON in the output"
    if not isinstance(data, dict):
        return "parse failed: JSON is not an object"
    for name, value in data.items():
        if name.endswith("_reason") and isinstance(value, str) and value.strip() and data.get(key) is None:
            return f"null with the instrument's reason -- {name}: {value.strip()}"
    return f"parse failed: {key} absent or null" if key else "parse failed: no parse_pattern"

def _meets_ceiling(value: float, ceiling: float, direction: str) -> bool:
    if direction == "higher_is_better":
        return value >= ceiling
    return value <= ceiling


def _regressed_vs_ref(value: float, ref: float, direction: str, tol_pct: float) -> tuple[bool, float]:
    if ref == 0:
        return False, 0.0
    if direction == "higher_is_better":
        delta_pct = ((ref - value) / abs(ref)) * 100.0
        return delta_pct > tol_pct, round(-delta_pct, 2)
    delta_pct = ((value - ref) / abs(ref)) * 100.0
    return delta_pct > tol_pct, round(delta_pct, 2)


def _select_value(values: list[float]) -> float:
    """The declared selection rule: p50 (median), NEVER the minimum.

    MEASURED 2026-11-26 (benchmarks/history.jsonl:3): `ledger_heartbeat_age_s`
    carried `value=1.1` with `samples=[55.4, 57.0, 1.1]` -- the fastest of three
    reads presented as the heartbeat age. A min cherry-picks an outlier and
    hides a slow writer; the population estimate is the median, and a caller
    that wants the tail must ask for p95 explicitly.
    """
    if not values:
        raise ValueError("no samples to select from")
    return float(statistics.median(values))


def _denominator_for(spec: dict, payload: dict | None, samples: list[float]) -> int:
    """The base of the measurement: how many units the value summarizes.

    A row without a denominator is a ratio with no population. Population rows
    print their own count beside the percentile (`playlist_serve_rows`); a
    fail-count names the serve population it came from; a count reads as its
    own base; and a single wall/sample read is 1 (or N for `--samples N`). A
    refused row carries 0 because it has no units.
    """
    key = str(spec.get("parse_pattern") or "").strip()
    if isinstance(payload, dict) and key:
        # The probe prints the population count BESIDE its percentile, and the
        # pairing is not a simple suffix strip: `playlist_serve_p95_ms` pairs
        # with `playlist_serve_rows`, while `stale_age_p95_ms` pairs with
        # `stale_rows` (budget-probe.py:158-160). An explicit table names both
        # shapes; a heuristic that only strips `_p95_ms` reads 100-row stale
        # populations as a denominator of 1.
        candidates = []
        for suffix in ("_p95_ms", "_age_s", "_ms"):
            if key.endswith(suffix):
                stem = key[: -len(suffix)]
                candidates.append(stem + "_rows")
                if suffix == "_p95_ms" and stem.endswith("_age"):
                    candidates.append(stem[: -len("_age")] + "_rows")
                # `stale_age_p95_ms` is the odd one: the probe prints the stale
                # population as `stale_rows`, but the family stem here is
                # `stale_age`, so the pair is NOT derivable by a suffix strip.
                # Name the actual key from the probe's own vocabulary instead
                # of guessing: budget-probe.py:158-160 emits `stale_rows`.
                # `stale_age_p95_ms` is the odd one: the probe prints the stale
                # population as `stale_rows`, which a suffix strip cannot reach.
                # When the twin/ledger does not carry that count, the honest
                # denominator is the sample count, never an invented population.
        if key.endswith("_fail_rows"):
            candidates.append(key[: -len("_fail_rows")] + "_serve_rows")
        for candidate in candidates:
            count = payload.get(candidate)
            if isinstance(count, (int, float)):
                return int(count)
        if key.endswith("_rows"):
            count = payload.get(key)
            if isinstance(count, (int, float)):
                return int(count)
    return len(samples)


def _select_baselines(history: list[dict], metrics: list[dict]) -> tuple[dict[str, dict[str, dict]], list[dict]]:
    """Pick a baseline PER TIER; never "the first label==baseline row".

    MEASURED 2026-11-26: the ledger held a basic-only baseline (row 1) and a
    subsystem-only baseline (row 2); taking the first baseline row meant the
    subsystem and e2e metrics were never compared against anything. The newest
    baseline row that carries at least one metric of a tier is that tier's
    reference, and the selected set is printed as `baseline_set`.
    """
    tiers = {str(m.get("tier") or "") for m in metrics}
    values: dict[str, dict[str, dict]] = {}
    sources: dict[str, dict] = {}
    for tier in tiers:
        tier_ids = {m["id"] for m in metrics if str(m.get("tier")) == tier}
        for row in reversed(history):
            if row.get("label") != "baseline":
                continue
            row_tier = str(row.get("tier_filter") or "all")
            if row_tier not in (tier, "all"):
                continue
            row_results = row.get("results", [])
            if not ({m.get("id") or "" for m in row_results} & tier_ids):
                continue
            picked = {m["id"]: {"value": m.get("value"), "label": row.get("label"),
                                "tier": row_tier, "tier_filter": row_tier,
                                "ts": row.get("ts"), "git_head": row.get("git_head")}
                      for m in row_results
                      if m.get("id") in tier_ids and m.get("value") is not None}
            if picked:
                values[tier] = picked
                sources[tier] = {"tier": tier, "label": row.get("label"),
                                 "tier_filter": row_tier, "ts": row.get("ts"),
                                 "git_head": row.get("git_head"),
                                 "metric_ids": sorted(picked)}
                break
    return values, [sources[t] for t in sorted(sources)]


def _load_history(hist_path: Path) -> list[dict]:
    if not hist_path.is_file():
        return []
    rows = []
    for line in hist_path.read_text(encoding="utf-8", errors="replace").splitlines():
        if line.strip():
            try:
                rows.append(json.loads(line))
            except json.JSONDecodeError:
                continue
    return rows


def cmd_probe(args: argparse.Namespace) -> int:
    """Emit the subsystem population from a repo-owned recorded twin.

    `state/preview-timing.jsonl` is gitignored, so a fresh checkout / GitHub
    runner has no ledger and the rail reported 0 rows -> CANNOT-RUN. The twin is
    tracked, immutable and replayable; the rail prints `population_source` on
    every row so a replay is never mistaken for a live heartbeat. A missing or
    malformed twin is a typed refusal, never a green with invented numbers.
    """
    repo = Path(args.repo).resolve()
    rel = str(args.twin or os.environ.get("VODRIP_BUDGET_TWIN") or BUDGET_TWIN)
    path = Path(rel)
    if not path.is_absolute():
        path = repo / path
    if not path.is_file():
        print(json.dumps({"ok": False, "verdict": "MISSING_POPULATION",
                          "missing_path_reason": f"recorded twin not found: {rel}",
                          "live_ledger_path": "state/preview-timing.jsonl"}))
        return 2
    try:
        twin = json.loads(path.read_text(encoding="utf-8", errors="replace"))
    except (ValueError, OSError) as exc:
        print(json.dumps({"ok": False, "verdict": "BAD_POPULATION",
                          "missing_path_reason": f"twin {rel} unreadable: {exc}"}))
        return 2
    metrics = twin.get("metrics")
    if not isinstance(metrics, dict) or not metrics:
        print(json.dumps({"ok": False, "verdict": "BAD_POPULATION",
                          "missing_path_reason": f"twin {rel} has no metrics object"}))
        return 2
    try:
        shown = str(path.resolve().relative_to(repo)).replace("\\", "/")
    except ValueError:
        shown = path.name
    out = {str(k): v for k, v in metrics.items()}
    out.update({
        "population_source": shown,
        "population_mode": str(twin.get("mode") or "recorded-replay"),
        "recorded_at": twin.get("recorded_at"),
        "recorded_git_head": twin.get("git_head"),
        "live_ledger_path": "state/preview-timing.jsonl",
    })
    print(json.dumps(out, sort_keys=True))
    return 0


def cmd_init(args: argparse.Namespace) -> int:
    repo = Path(args.repo).resolve()
    bdir = repo / "benchmarks"
    bdir.mkdir(parents=True, exist_ok=True)
    bpath = bdir / "budgets.json"
    if not bpath.is_file() or args.force:
        bpath.write_text(json.dumps(STARTER_BUDGETS, indent=2) + "\n", encoding="utf-8", newline="\n")
    hpath = bdir / "history.jsonl"
    if not hpath.exists():
        hpath.write_text("", encoding="utf-8", newline="\n")
    print(json.dumps({"ok": True, "budgets": str(bpath), "history": str(hpath)}, indent=2))
    return 0


def cmd_run(args: argparse.Namespace) -> int:
    repo = Path(args.repo).resolve()
    bpath = repo / "benchmarks" / "budgets.json"
    hpath = repo / "benchmarks" / "history.jsonl"
    if not bpath.is_file():
        print(json.dumps({"ok": False, "verdict": "MISSING_BUDGETS", "error": f"not found: {bpath}"}))
        return 2

    cfg = json.loads(bpath.read_text(encoding="utf-8"))
    tol_pct = float(cfg.get("regression_tolerance_pct", 10.0))
    metrics = cfg.get("metrics", [])
    if args.tier != "all":
        metrics = [m for m in metrics if m.get("tier") == args.tier]

    history = _load_history(hpath)
    baseline_vals, baseline_set = _select_baselines(history, metrics)

    changed = _changed_files(repo, args.base) if args.blast_radius else []
    results = []
    failures = []

    n_samples = max(1, int(getattr(args, "samples", 1) or 1))
    for spec in metrics:
        mid = spec["id"]
        tier = str(spec.get("tier") or args.tier)
        cmd = str(spec.get("command") or "").strip()
        direction = str(spec.get("direction") or "lower_is_better")
        ceiling = float(spec.get("ceiling", 0.0))
        contract_cap = spec.get("contract_cap")
        cap_value = float(contract_cap) if isinstance(contract_cap, (int, float)) else None
        unfailable = (cap_value is not None
                      and direction == "lower_is_better"
                      and ceiling >= cap_value)
        if not cmd:
            results.append({"id": mid, "tier": tier, "verdict": "UNMEASURED",
                            "value": None, "ceiling": ceiling, "denominator": 0})
            failures.append(f"{mid}: UNMEASURED (empty command)")
            continue

        sample_vals: list[float] = []
        payload: dict | None = None
        bad: tuple[str, object] | None = None
        bad_out = ""
        for _ in range(n_samples):
            rc, out, wall_ms = _run(cmd, cwd=repo, shell=True,
                                    timeout=float(spec.get("timeout_s", 120.0)))
            if str(spec.get("parse_mode")) == "json_key":
                try:
                    parsed = json.loads(out)
                    if isinstance(parsed, dict):
                        payload = parsed
                except (ValueError, TypeError):
                    pass
            if rc is None:
                bad = bad or ("TIMEOUT", wall_ms)
                bad_out = bad_out or out
                continue
            if rc != 0:
                bad = bad or ("FAIL", rc)
                bad_out = bad_out or out
                continue
            value = _extract_value(spec, out, wall_ms)
            if value is None:
                bad = bad or ("CANNOT-MEASURE", None)
                bad_out = bad_out or out
                continue
            sample_vals.append(float(value))

        # A single refused sample refuses the row: a median over only the runs
        # that happened to answer is a cherry-pick with extra steps.
        if bad is not None:
            kind, extra = bad
            if kind == "TIMEOUT":
                results.append({"id": mid, "tier": tier, "verdict": "TIMEOUT",
                                "value": extra, "ceiling": ceiling, "denominator": 0})
                failures.append(f"{mid}: TIMEOUT ({extra}ms)")
            elif kind == "FAIL":
                results.append({"id": mid, "tier": tier, "verdict": "FAIL", "rc": extra,
                                "value": None, "ceiling": ceiling, "denominator": 0,
                                "tail": bad_out[-300:]})
                failures.append(f"{mid}: command exited {extra}")
            else:
                results.append({"id": mid, "tier": tier, "verdict": "CANNOT-MEASURE",
                                "value": None, "ceiling": ceiling, "denominator": 0})
                failures.append(f"{mid}: CANNOT-MEASURE ({_null_reason(spec, bad_out)})")
            continue

        # The declared selection rule is p50; a min would read the fastest
        # sample as if it were the population. `samples` travels on the row so
        # an auditor can recompute the value.
        val = _select_value(sample_vals)
        population_source = payload.get("population_source") if payload else None
        denominator = _denominator_for(spec, payload, sample_vals)

        base = baseline_vals.get(tier, {}).get(mid)
        base_val = base.get("value") if base else None
        over_ceiling = not _meets_ceiling(val, ceiling, direction)
        regressed = False
        delta_pct = None
        if base_val is not None:
            regressed, delta_pct = _regressed_vs_ref(val, float(base_val), direction, tol_pct)

        # Optional RED-arm verification
        red_ok = None
        red_cmd = str(spec.get("red_arm_cmd") or "").strip()
        if args.verify_red and red_cmd:
            rrc, _, _ = _run(red_cmd, cwd=repo, shell=True, timeout=60.0)
            red_ok = (rrc != 0)
            if not red_ok:
                failures.append(f"{mid}: FALSE-GREEN (red_arm_cmd exited 0)")

        verdict = "PASS"
        if unfailable:
            verdict = "CEILING-UNFAILABLE"
            failures.append(f"{mid}: CEILING-UNFAILABLE (ceiling {ceiling} >= contract_cap "
                            f"{cap_value}; no sample could exceed the contract bound)")
        elif over_ceiling:
            verdict = "OVER"
            failures.append(f"{mid}: OVER ceiling ({val} vs {ceiling} {spec.get('unit','')})")
        elif regressed:
            # Tolerance is enforced on every run, gate or not: a delta past
            # regression_tolerance_pct is a REGRESSION, never a PASS.
            verdict = "REGRESSED"
            failures.append(f"{mid}: REGRESSED vs {base.get('label')}/{tier} baseline "
                            f"({val} vs {base_val}, delta={delta_pct:+.1f}% > {tol_pct}%)")
        elif red_ok is False:
            verdict = "FALSE-GREEN"

        blast_hit = False
        if changed:
            watched = list(spec.get("owner_paths") or []) + list(spec.get("blast_radius_callers") or [])
            blast_hit = any(any(c.startswith(w) or w in c for w in watched) for c in changed)

        results.append({
            "id": mid,
            "tier": tier,
            "metric": spec.get("metric_name"),
            "unit": spec.get("unit"),
            "direction": direction,
            "value": val,
            "samples": sample_vals,
            "selection_rule": SELECTION_RULE,
            "denominator": denominator,
            "ceiling": ceiling,
            "contract_cap": contract_cap,
            "baseline": base_val,
            "baseline_source": ({"label": base.get("label"), "tier": base.get("tier"),
                                 "tier_filter": base.get("tier_filter"), "ts": base.get("ts"),
                                 "git_head": base.get("git_head")} if base else None),
            "delta_vs_baseline_pct": delta_pct,
            "blast_radius_touched": blast_hit,
            "population_source": population_source,
            "verdict": verdict,
        })

    # Verify E2E coverage exists in budgets when running --gate
    if args.gate:
        tiers_present = {m.get("tier") for m in cfg.get("metrics", [])}
        if "e2e" not in tiers_present:
            failures.append("budgets.json missing required 'e2e' tier metric")

    metrics_compared = sum(1 for r in results
                           if r.get("baseline") is not None
                           and r.get("delta_vs_baseline_pct") is not None)
    if metrics_compared:
        regression_check = "RUN"
    elif args.label == "baseline":
        regression_check = "ESTABLISHED-BASELINE"
    else:
        # No comparison is never GREEN: the 2026-11-27 gate row carried
        # metrics_compared=0 and passed=true, which is the defect this refuses.
        regression_check = "NOT-RUN-NO-BASELINE"
        failures.append("regression_check NOT-RUN-NO-BASELINE: no baseline row matched "
                        f"tier(s) {sorted({str(r.get('tier')) for r in results})}; "
                        "a gate run without a comparison is never a PASS")
    baseline_gaps = [{"id": r["id"], "tier": r.get("tier"),
                      "reason": "no baseline row for this tier"}
                     for r in results
                     if r.get("baseline") is None
                     and r.get("verdict") in ("PASS", "OVER", "REGRESSED", "FALSE-GREEN")]

    # A row whose value could not be read is a REFUSAL, not a breach: the probe
    # nulls its latency keys under load (`budget-probe.py:latency_refused`), and a
    # 0 ms failure inside a p95 is not a sample (the segment_fail rule). Folding
    # both into rc 1 made a saturated box read as a product red — measured
    # 2026-11-26, `budgets:subsystem` reported REFUSED at 59.6 % CPU with three
    # CANNOT-MEASURE latency rows and zero OVER rows. rc 3 is the typed refusal
    # the gate already maps to CANNOT-RUN.
    no_claim = [r["id"] for r in results if r.get("verdict") == "CANNOT-MEASURE"]
    fatal = [f for f in failures
             if not any(f.startswith(f"{mid}:") for mid in no_claim)
             and not f.startswith("regression_check NOT-RUN-NO-BASELINE")
             and "CEILING-UNFAILABLE" not in f]

    snapshot = {
        "ts": _now_iso(),
        "label": args.label,
        "git_head": _git_head(repo),
        "tier_filter": args.tier,
        "selection_rule": SELECTION_RULE,
        "samples_per_metric": n_samples,
        "regression_check": regression_check,
        "metrics_compared": metrics_compared,
        "metrics_total": len(metrics),
        "baseline_set": baseline_set,
        "baseline_gaps": baseline_gaps,
        "passed": len(failures) == 0,
        "failure_count": len(failures),
        "failures": failures,
        "no_claim_rows": no_claim,
        "results": results,
    }
    if not args.no_record:
        hpath.parent.mkdir(parents=True, exist_ok=True)
        with open(hpath, "a", encoding="utf-8", newline="\n") as fh:
            fh.write(json.dumps(snapshot) + "\n")

    print(json.dumps(snapshot, indent=2))
    if not failures:
        return 0
    return 1 if fatal else 3


def cmd_compare(args: argparse.Namespace) -> int:
    repo = Path(args.repo).resolve()
    history = _load_history(repo / "benchmarks" / "history.jsonl")
    if len(history) < 1:
        print(json.dumps({"ok": False, "error": "no benchmark history recorded yet"}))
        return 2
    before = next((r for r in history if r.get("label") == args.from_label), history[0])
    after = next((r for r in reversed(history) if r.get("label") == args.to_label), history[-1]) if args.to_label != "latest" else history[-1]

    bmap = {m["id"]: m for m in before.get("results", [])}
    amap = {m["id"]: m for m in after.get("results", [])}
    rows = []
    for mid in sorted(set(bmap) | set(amap)):
        bm, am = bmap.get(mid, {}), amap.get(mid, {})
        bv, av = bm.get("value"), am.get("value")
        pct = None
        if isinstance(bv, (int, float)) and isinstance(av, (int, float)) and bv != 0:
            pct = round(((av - bv) / abs(bv)) * 100.0, 2)
        rows.append({
            "id": mid,
            "tier": am.get("tier") or bm.get("tier"),
            "unit": am.get("unit") or bm.get("unit"),
            "before": bv,
            "after": av,
            "delta_pct": pct,
            "denominator": am.get("denominator") if "denominator" in am else bm.get("denominator"),
            "ceiling": am.get("ceiling") or bm.get("ceiling"),
            "before_verdict": bm.get("verdict"),
            "after_verdict": am.get("verdict"),
        })
    print(json.dumps({
        "ok": True,
        "from": {"label": before.get("label"), "git_head": before.get("git_head"), "ts": before.get("ts")},
        "to": {"label": after.get("label"), "git_head": after.get("git_head"), "ts": after.get("ts")},
        "history_entries": len(history),
        "comparison": rows,
    }, indent=2))
    return 0


def cmd_verify_history(args: argparse.Namespace) -> int:
    """Audit the ledger against the five integrity rules.

    A history file is evidence, so the rail re-reads it and refuses the shapes
    that made an old ledger lie: a value cherry-picked from its samples, a delta
    past tolerance labelled PASS, a green with no comparison, a ceiling that
    drifts between budgets/history, and a ceiling at or above the metric's
    contract cap (unfailable by construction). Every result row must also carry
    a denominator.
    """
    repo = Path(args.repo).resolve()
    hpath = repo / "benchmarks" / "history.jsonl"
    bpath = repo / "benchmarks" / "budgets.json"
    history = _load_history(hpath)
    if not history:
        print(json.dumps({"ok": False, "verdict": "NO-HISTORY",
                          "error": f"no benchmark history at {hpath}"}))
        return 3
    cfg: dict = {}
    if bpath.is_file():
        try:
            cfg = json.loads(bpath.read_text(encoding="utf-8"))
        except (ValueError, OSError):
            cfg = {}
    tol_pct = float(cfg.get("regression_tolerance_pct", 10.0))
    budgets_by_id = {m.get("id"): m for m in cfg.get("metrics", []) if m.get("id")}
    violations: list[dict] = []
    ceilings: dict[str, list[tuple[str, float]]] = {}
    for mid, spec in budgets_by_id.items():
        if isinstance(spec.get("ceiling"), (int, float)):
            ceilings.setdefault(str(mid), []).append(("budgets.json", float(spec["ceiling"])))

    for index, row in enumerate(history, 1):
        for result in row.get("results", []):
            mid = result.get("id")
            if mid is None:
                continue
            if not isinstance(result.get("denominator"), int):
                violations.append({
                    "row": index, "metric_id": mid, "kind": "MISSING-DENOMINATOR",
                    "detail": f"row {index} {mid} has denominator="
                              f"{result.get('denominator')!r}; every row must declare its base"})
            samples = result.get("samples")
            if isinstance(samples, list) and len(samples) >= 2:
                numeric = [float(s) for s in samples if isinstance(s, (int, float))]
                if len(numeric) == len(samples):
                    expected = _select_value(numeric)
                    actual = result.get("value")
                    if isinstance(actual, (int, float)) and abs(float(actual) - expected) > 1e-9:
                        violations.append({
                            "row": index, "metric_id": mid, "kind": "SELECTION-VIOLATION",
                            "detail": f"row {index} {mid} value={actual} but {SELECTION_RULE} of "
                                      f"{samples} is {expected} (min={min(numeric)}); "
                                      "a min is not a sample selection"})
            delta = result.get("delta_vs_baseline_pct")
            if isinstance(delta, (int, float)) and result.get("verdict") == "PASS":
                direction = str(result.get("direction")
                                or budgets_by_id.get(mid, {}).get("direction")
                                or "lower_is_better")
                regressing = float(delta) if direction == "lower_is_better" else -float(delta)
                if regressing > tol_pct:
                    violations.append({
                        "row": index, "metric_id": mid, "kind": "TOLERANCE-VIOLATION",
                        "detail": f"row {index} {mid} delta={regressing:+.2f}% > tolerance "
                                  f"{tol_pct}% but verdict=PASS"})
            if isinstance(result.get("ceiling"), (int, float)):
                ceilings.setdefault(str(mid), []).append(
                    (f"history:{index}", float(result["ceiling"])))
        if (row.get("regression_check") == "NOT-RUN-NO-BASELINE"
                and row.get("passed") is True
                and int(row.get("metrics_compared") or 0) == 0):
            violations.append({
                "row": index, "metric_id": "*", "kind": "NO-BASELINE-GREEN",
                "detail": f"row {index} passed=true with regression_check=NOT-RUN-NO-BASELINE "
                          "and metrics_compared=0; no comparison is never GREEN"})
        if row.get("passed") is True:
            refused = [str(r.get("id") or "") for r in row.get("results", [])
                       if r.get("verdict") == "CANNOT-MEASURE"]
            if refused:
                violations.append({
                    "row": index, "metric_id": ",".join(refused),
                    "kind": "GREEN-WITH-REFUSAL",
                    "detail": f"row {index} passed=true while {len(refused)} row(s) are CANNOT-MEASURE"})

    for mid, seen in sorted(ceilings.items()):
        values = {value for _, value in seen}
        if len(values) > 1:
            violations.append({
                "row": None, "metric_id": mid, "kind": "CEILING-DRIFT",
                "detail": f"{mid} ceiling drifts across sources: "
                          + ", ".join(f"{source}={value}" for source, value in seen)})
        cap = budgets_by_id.get(mid, {}).get("contract_cap")
        spec_direction = str(budgets_by_id.get(mid, {}).get("direction") or "")
        if (isinstance(cap, (int, float)) and values
                and (spec_direction == "lower_is_better" or not spec_direction)
                and max(values) >= float(cap)):
            violations.append({
                "row": None, "metric_id": mid, "kind": "CEILING-UNFAILABLE",
                "detail": f"{mid} ceiling {max(values)} >= contract_cap {cap}; "
                          "no sample could exceed the contract bound"})

    kinds = sorted({v["kind"] for v in violations})
    payload = {
        "ok": not violations,
        "verdict": "PASS" if not violations else "REFUSED",
        "selection_rule": SELECTION_RULE,
        "rows_checked": len(history),
        "violations": violations,
        "violation_kinds": kinds,
    }
    print(json.dumps(payload, indent=2))
    return 0 if not violations else 3


def _selftest() -> int:
    base_tmp = Path("G:/Temp") if (os.name == "nt" and Path("G:/Temp").exists()) else Path(tempfile.gettempdir())
    with tempfile.TemporaryDirectory(prefix="revival-bench-test-", dir=str(base_tmp)) as td:
        repo = Path(td)
        # `sys.executable` here is `C:\Program Files\Python311\python.exe`, and a
        # shell command without quotes dies as "'C:\Program' is not recognized" —
        # measured 2026-11-26, this selftest could not pass on that install.
        py = f'"{sys.executable}"'
        assert main(["init", "--repo", str(repo)]) == 0
        budgets = {
            "schema": "revival.budgets/v1",
            "regression_tolerance_pct": 10.0,
            "metrics": [
                {
                    "id": "basic.parse_score",
                    "tier": "basic",
                    "input_desc": "sample payload",
                    "output_desc": "latency_ms",
                    "metric_name": "latency_ms",
                    "unit": "ms",
                    "direction": "lower_is_better",
                    "ceiling": 100.0,
                    "command": f"{py} -c \"import json; print(json.dumps({{'ms': 50.0}}))\"",
                    "parse_mode": "json_key",
                    "parse_pattern": "ms",
                },
                {
                    "id": "e2e.accuracy",
                    "tier": "e2e",
                    "input_desc": "golden set",
                    "output_desc": "accuracy_pct",
                    "metric_name": "accuracy",
                    "unit": "pct",
                    "direction": "higher_is_better",
                    "ceiling": 90.0,
                    "command": f"{py} -c \"print('ACC=95.0')\"",
                    "parse_mode": "regex",
                    "parse_pattern": r"ACC=([0-9.]+)",
                },
            ],
        }
        (repo / "benchmarks" / "budgets.json").write_text(json.dumps(budgets, indent=2), encoding="utf-8")
        # Baseline passes
        assert main(["run", "--repo", str(repo), "--label", "baseline", "--gate"]) == 0
        # RED arm: degrade latency from 50ms -> 80ms (>10% regression vs baseline even though <100 ceiling!)
        budgets["metrics"][0]["command"] = f"{py} -c \"import json; print(json.dumps({{'ms': 80.0}}))\""
        (repo / "benchmarks" / "budgets.json").write_text(json.dumps(budgets, indent=2), encoding="utf-8")
        assert main(["run", "--repo", str(repo), "--label", "wave-1-regressed", "--gate"]) == 1
        # Improve to 30ms -> passes
        budgets["metrics"][0]["command"] = f"{py} -c \"import json; print(json.dumps({{'ms': 30.0}}))\""
        (repo / "benchmarks" / "budgets.json").write_text(json.dumps(budgets, indent=2), encoding="utf-8")
        assert main(["run", "--repo", str(repo), "--label", "after", "--gate"]) == 0
        assert main(["compare", "--repo", str(repo), "--from-label", "baseline", "--to-label", "after"]) == 0
        # REFUSAL arm: a row whose value cannot be read is rc 3, never a red —
        # the code a real breach returns must stay distinguishable from "no
        # sample" (measured 2026-11-26: three CANNOT-MEASURE latency rows at
        # 59.6 % CPU came back as REFUSED, rc 1).
        budgets["metrics"][0]["parse_pattern"] = "absent_key"
        (repo / "benchmarks" / "budgets.json").write_text(json.dumps(budgets, indent=2), encoding="utf-8")
        assert main(["run", "--repo", str(repo), "--label", "no-claim", "--gate"]) == 3
        # A red still wins over a refusal: one OVER row beside a no-claim row is rc 1.
        budgets["metrics"][0]["parse_mode"] = "regex"
        budgets["metrics"][0]["parse_pattern"] = r"ACC=([0-9.]+)"
        budgets["metrics"][0]["command"] = f"{py} -c \"print('ACC=500.0')\""  # 500 > ceiling 100 -> OVER
        budgets["metrics"][1]["parse_pattern"] = r"NOPE=([0-9.]+)"
        (repo / "benchmarks" / "budgets.json").write_text(json.dumps(budgets, indent=2), encoding="utf-8")
        assert main(["run", "--repo", str(repo), "--label", "red-and-refused", "--gate"]) == 1
        # Recorded-population arm: a tracked twin is a real population, and a
        # missing twin refuses with the path instead of inventing numbers.
        twin_path = Path(td) / "budget-twin.json"
        twin_path.write_text(json.dumps({"schema": "revival.budget-twin/v1",
                                         "mode": "recorded-replay",
                                         "metrics": {"playlist_serve_p95_ms": 250.0}}), encoding="utf-8")
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc_twin = cmd_probe(argparse.Namespace(repo=str(repo), twin=str(twin_path)))
        probe_payload = json.loads(buf.getvalue())
        assert rc_twin == 0 and probe_payload["playlist_serve_p95_ms"] == 250.0
        assert probe_payload["population_mode"] == "recorded-replay"
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc_missing = cmd_probe(argparse.Namespace(repo=str(repo), twin="harness/twins/absent.json"))
        assert rc_missing == 2 and "absent.json" in buf.getvalue()

        # INTEGRITY arms (2026-12-02): the five defects this rail now refuses.

        # (4) p50 selection, never a min: samples [55.4, 57.0, 1.1] select 55.4.
        counter = repo / "median_counter.py"
        counter.write_text(
            "import json\n"
            "from pathlib import Path\n"
            "p = Path(__file__).with_name('median_counter.txt')\n"
            "n = int(p.read_text()) if p.is_file() else 0\n"
            "p.write_text(str(n + 1))\n"
            "print(json.dumps({'ms': [55.4, 57.0, 1.1][n % 3]}))\n",
            encoding="utf-8",
        )
        budgets = {
            "schema": "revival.budgets/v1",
            "regression_tolerance_pct": 15.0,
            "metrics": [
                {"id": "basic.parse_score", "tier": "basic", "direction": "lower_is_better",
                 "ceiling": 100.0,
                 "command": f"{py} -c \"import json; print(json.dumps({{'ms': 30.0}}))\"",
                 "parse_mode": "json_key", "parse_pattern": "ms"},
                {"id": "basic.median_probe", "tier": "basic", "direction": "lower_is_better",
                 "ceiling": 1000.0, "command": f'{py} "{counter}"',
                 "parse_mode": "json_key", "parse_pattern": "ms"},
            ],
        }
        (repo / "benchmarks" / "budgets.json").write_text(json.dumps(budgets, indent=2), encoding="utf-8")
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc_median = main(["run", "--repo", str(repo), "--label", "median",
                              "--samples", "3"])
        snap = json.loads(buf.getvalue())
        med = next(r for r in snap["results"] if r["id"] == "basic.median_probe")
        assert rc_median == 0 and med["value"] == 55.4, (rc_median, med)
        assert med["samples"] == [55.4, 57.0, 1.1] and med["selection_rule"] == "p50"
        assert med["denominator"] == 3

        # (2) no comparison is never GREEN: no baseline -> refusal (3), not PASS.
        (repo / "benchmarks" / "history.jsonl").write_text("", encoding="utf-8", newline="\n")
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc_nobase = main(["run", "--repo", str(repo), "--label", "gate"])
        snap = json.loads(buf.getvalue())
        assert rc_nobase == 3 and snap["passed"] is False
        assert snap["regression_check"] == "NOT-RUN-NO-BASELINE" and snap["metrics_compared"] == 0

        # (5) an unfailable ceiling (>= contract_cap) is a typed refusal.
        budgets["metrics"] = [{"id": "subsystem.stale_rung_age_p95_ms", "tier": "subsystem",
                               "direction": "lower_is_better", "ceiling": 12000.0,
                               "contract_cap": 12000.0,
                               "command": f"{py} -c \"import json; print(json.dumps({{'v': 100.0}}))\"",
                               "parse_mode": "json_key", "parse_pattern": "v"}]
        (repo / "benchmarks" / "budgets.json").write_text(json.dumps(budgets, indent=2), encoding="utf-8")
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc_cap = main(["run", "--repo", str(repo), "--label", "cap"])
        snap = json.loads(buf.getvalue())
        assert rc_cap == 3 and snap["results"][0]["verdict"] == "CEILING-UNFAILABLE"

        # (1)(2)(3)(4)(5) verify-history re-audits a ledger carrying the defects.
        history_rows = [
            {"ts": "2026-11-26T19:58:42Z", "label": "baseline", "tier_filter": "basic",
             "passed": True, "results": [
                 {"id": "basic.health_localhost_ms", "tier": "basic",
                  "direction": "lower_is_better", "value": 14.9, "ceiling": 250.0,
                  "baseline": 12.7, "delta_vs_baseline_pct": 17.32, "verdict": "PASS"}]},
            {"ts": "2026-11-26T19:58:46Z", "label": "baseline", "tier_filter": "subsystem",
             "passed": True, "results": [
                 {"id": "subsystem.stale_rung_age_p95_ms", "tier": "subsystem",
                  "direction": "lower_is_better", "value": 8839.0, "ceiling": 12000.0,
                  "denominator": 100, "verdict": "PASS"}]},
            {"ts": "2026-11-26T23:01:01Z", "label": "after", "tier_filter": "all",
             "passed": False, "results": [
                 {"id": "subsystem.stale_rung_age_p95_ms", "tier": "subsystem",
                  "direction": "lower_is_better", "value": 7334.0, "ceiling": 8000.0,
                  "denominator": 100, "verdict": "PASS"},
                 {"id": "subsystem.ledger_heartbeat_age_s", "tier": "subsystem",
                  "direction": "lower_is_better", "value": 1.1,
                  "samples": [55.4, 57.0, 1.1], "ceiling": 180.0,
                  "denominator": 3, "verdict": "PASS"}]},
            {"ts": "2026-11-27T08:59:23Z", "label": "gate", "tier_filter": "basic",
             "regression_check": "NOT-RUN-NO-BASELINE", "metrics_compared": 0,
             "passed": True, "results": [
                 {"id": "basic.api_reachable", "tier": "basic", "verdict": "CANNOT-MEASURE",
                  "value": None, "ceiling": 1.0}]},
        ]
        (repo / "benchmarks" / "history.jsonl").write_text(
            "\n".join(json.dumps(r) for r in history_rows) + "\n", encoding="utf-8", newline="\n")
        budgets["metrics"] = [{"id": "subsystem.stale_rung_age_p95_ms", "tier": "subsystem",
                               "direction": "lower_is_better", "ceiling": 8000.0,
                               "contract_cap": 12000.0, "parse_mode": "json_key",
                               "parse_pattern": "v"}]
        (repo / "benchmarks" / "budgets.json").write_text(json.dumps(budgets, indent=2), encoding="utf-8")
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc_audit = cmd_verify_history(argparse.Namespace(repo=str(repo)))
        audit = json.loads(buf.getvalue())
        kinds = set(audit["violation_kinds"])
        assert rc_audit == 3 and {"TOLERANCE-VIOLATION", "SELECTION-VIOLATION",
                                  "NO-BASELINE-GREEN", "CEILING-DRIFT",
                                  "CEILING-UNFAILABLE", "MISSING-DENOMINATOR"} <= kinds, kinds

        # Hard timeout arm: a shell child that sleeps past the deadline must be
        # killed with its tree at the declared ceiling, not 109 s later.
        rrc, _, dt_to = _run(f'{py} -c "import time; time.sleep(30)"', repo, shell=True, timeout=0.5)
        assert rrc is None and dt_to < 4000.0, (rrc, dt_to)
    print(json.dumps({"selftest": "PASS", "script": "benchmark_history.py", "arms": 13}))
    return 0


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Project Revival Benchmark, Metric Budgets, Blast-Radius Gate, & History")
    ap.add_argument("--selftest", action="store_true")
    sub = ap.add_subparsers(dest="cmd")

    p_init = sub.add_parser("init")
    p_init.add_argument("--repo", default=".")
    p_init.add_argument("--force", action="store_true")

    p_run = sub.add_parser("run")
    p_run.add_argument("--repo", default=".")
    p_run.add_argument("--label", default="wave")
    p_run.add_argument("--tier", default="all", choices=["all", "basic", "subsystem", "e2e"])
    p_run.add_argument("--gate", action="store_true")
    p_run.add_argument("--blast-radius", action="store_true")
    p_run.add_argument("--base", default="HEAD~1")
    p_run.add_argument("--verify-red", action="store_true")
    p_run.add_argument("--no-record", action="store_true")
    p_run.add_argument("--samples", type=int, default=1,
                       help="repeat each command; the value is the p50 of the samples, never the min")

    p_probe = sub.add_parser("probe", help="emit a tracked subsystem population twin as probe JSON")
    p_probe.add_argument("--repo", default=".")
    p_probe.add_argument("--twin", default="", help=f"twin path (default: {BUDGET_TWIN}, overridable by env VODRIP_BUDGET_TWIN)")

    p_cmp = sub.add_parser("compare")
    p_cmp.add_argument("--repo", default=".")
    p_cmp.add_argument("--from-label", default="baseline")
    p_cmp.add_argument("--to-label", default="latest")

    p_verify = sub.add_parser("verify-history",
                              help="audit the ledger for selection/tolerance/baseline/ceiling defects")
    p_verify.add_argument("--repo", default=".")

    args = ap.parse_args(argv)
    if args.selftest:
        return _selftest()
    if args.cmd == "init":
        return cmd_init(args)
    if args.cmd == "run":
        return cmd_run(args)
    if args.cmd == "probe":
        return cmd_probe(args)
    if args.cmd == "compare":
        return cmd_compare(args)
    if args.cmd == "verify-history":
        return cmd_verify_history(args)
    ap.print_help()
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
