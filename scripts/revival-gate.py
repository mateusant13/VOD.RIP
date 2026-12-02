"""One command for every revival rail, each of which already owns its verdict.

Why this exists: the gates are cheap (the budget rail is 0.3 s, the feature map
1.6 s, the friction audit 2.4 s, codeintel health 0.3 s), but they were only ever
run when somebody remembered the shell line. Measured 2026-11-26: the tree had
`benchmarks/budgets.json` with an empty command (UNMEASURED by construction) and
`harness/twins/` empty while `revival/COMMANDS.md` promised both — a gate nobody
invokes is documentation.

This is a wrapper, not a second registry. Every rail script is vendored under
`harness/rails/` so a fresh checkout (and a GitHub runner) can run it:
- budget verdicts come from `harness/rails/benchmark_history.py --gate` over
  `benchmarks/budgets.json` (never re-implemented here),
- feature map from `harness/rails/feature_map_sync.py --gate`,
- friction from `harness/rails/loop_friction_audit.py --gate`,
- angles from `scripts/angles-harness.py --json` (owned by lane W1; a missing
  file is CANNOT-RUN, never a pass),
- code baseline from the external `codeintel health` binary (balance only) —
  absent in CI, it reads CANNOT-RUN, never PASS.

    py -3 scripts/revival-gate.py                        # six default rails required
    py -3 scripts/revival-gate.py --require budgets:basic,feature_map,angles --json
    py -3 scripts/revival-gate.py --add budgets:e2e      # opt-in journeys rail
    py -3 scripts/revival-gate.py --meta-only
    py -3 scripts/revival-gate.py --selfcheck

`CI_RAILS` is the contract scripts/verify.ps1 passes as `--require`: a fresh runner
can always judge those three. `budgets:subsystem` needs gitignored live data, the
codeintel binary is external, and `budgets:e2e` drives a browser, so none is
required there. Every rail still prints its verdict; an opt-in rail that was not
requested prints `NOT-APPLICABLE`, and a red rail is never reported as PASS.

Exit codes: 0 every REQUIRED rail green; 2 a required rail refused; 3 a required
rail could not be judged (missing script, unparseable output, unknown --require
name). A non-required rail that is red is printed as NOT-APPLICABLE and never
changes the exit code — omission must be visible, not silent.

A gate that executed ZERO rails is rc 3 `CANNOT-RUN / NO-RAILS-RAN` and never
prints `GREEN`, whatever flag caused the emptiness (`--meta-only`, a require-list
of only opt-in rails). `SKIPPED-OPT-IN` may stay non-failing only when at least
one other rail actually ran, because then the run still judged something.
"""
from __future__ import annotations

import json
import importlib.util
import os
import subprocess
import sys
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
RAILS = os.path.join(ROOT, "harness", "rails")
MIN_BALANCE = 40  # codeintel health balance_score; 55 measured 2026-11-26

# MEASURED 2026-11-27 on this box (watcher run --cpu 6 --io very-low, unique jobs,
# no full-table run): `angles-harness.py --only boot/ --budget 240` ran 24/24 rows
# in 44.10 s (1.84 s/row; boot/A2-known-answer 16.70 s). Four named locked rows
# cost 13.05 s (channel-discovery/A2), 18.17 s (live-preview/A2), 19.12 s
# (platform-switching/A2) and 16.70 s (boot/A2); 98 of the 336 rows take the
# machine-wide heavy lock. The prior serial estimate is 2900 s, with 84.72 s and
# 41.17 s slowest locked rows; --budget 700 starved ~50 rows and the 780 s
# ceiling killed the child before JSON. MEASURED 2026-11-27: a full pass over all
# 336 rows finished in 1395.25 s and came back with three NAMED bad rows
# (worker-transcribe/A3-steady-state-decay, worker-transcribe/A16-resource-ceiling,
# platform-switching/A9-stale-cache) instead of a starved table, so the estimate
# above was 2x the truth and a 3335 s budget would sit idle for half an hour.
# MEASURED 2026-11-28: a full 357-row table under `watcher run --cpu 20 --single
# AnglesFullBudgetMeasure --io very-low --timeout 3300 -- py -3 scripts/angles-harness.py
# --budget 3000 --json` finished in 1505.8 s child wall with zero budget-starved
# rows (315 PASS / 29 FAIL / 13 CANNOT-MEASURE, all named). That is the new wall,
# not a projection. The retired 1800 s budget starved named rows in the real
# verify run at `req 1800.56s`, so this budget carries >= 50% headroom over the
# measured wall: 1505.8 * 1.5 = 2258.7 s, rounded up to 2400 s. A genuine
# starvation stays a NAMED CANNOT-MEASURE; the budget never hides it.
ANGLES_MEASURED_WALL_S = 1505.8
ANGLES_MIN_HEADROOM = 1.5
RETIRED_ANGLES_BUDGET_S = 1800
ANGLES_BUDGET_S = 2400
ANGLES_CEILING_S = ANGLES_BUDGET_S + 300  # 2700 (12.5% margin)

# MEASURED 2026-11-27: the bare `codeintel` binary DOES resolve here
# (H:/Python311/Scripts/codeintel.exe) and `python -m codeintel` resolves too,
# but `codeintel health . --panorama --json` with no declared wall prints a
# `health_supervise_refusal` with error=CANNOT-MEASURE and no `balance_score`:
# codeintel/health/never_fails.py::supervise refuses when neither --deadline,
# --budget, --budget-ms nor the WALL env is present. With `--deadline 30` the
# same producer reported a REAL balance_score=37 in the 2026-11-27 reading
# (floor 40), so the rail can refuse on a measured number instead of inventing
# one from None.
# MEASURED 2026-11-28 after the telemetry reader fix: the same command under
# `watcher run --cpu 20 --single` returned balance_score=42 (telemetry 20/20,
# entries=5), so the floor 40 is cleared; 27/37/55/65 are historical readings
# from before the fix or with no single declared wall.
# The floor stays 40: an undeclared wall may never invent a pass.
CODEINTEL_DEADLINE_S = 30.0
CODEINTEL_TIMEOUT_S = 300.0
ALL_RAILS = ("budgets:basic", "budgets:subsystem", "feature_map", "loop_friction",
             "codeintel_balance", "angles", "budgets:e2e")
CI_RAILS = ("budgets:basic", "feature_map", "angles")
DEFAULT_RAILS = tuple(r for r in ALL_RAILS if r != "budgets:e2e")


# console-hidden children: a console-less parent that spawns paints a window on the
# owner's screen (AGENTS.md law 10; impl-gate SUBPROCESS-NO-CONSOLE).
CREATE_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)
if os.name == "nt":
    _SI = subprocess.STARTUPINFO()
    _SI.dwFlags |= subprocess.STARTF_USESHOWWINDOW
    _SI.wShowWindow = subprocess.SW_HIDE
else:
    _SI = None

def _py(script: str, *args: str, timeout: float = 300.0) -> tuple[int, str]:
    cmd = [sys.executable, script, *args]
    try:
        proc = subprocess.run(cmd, cwd=ROOT, capture_output=True, text=True,
                              encoding="utf-8", errors="replace", timeout=timeout,
                              creationflags=CREATE_NO_WINDOW, startupinfo=_SI)
        return proc.returncode, (proc.stdout or "") + (proc.stderr or "")
    except (OSError, subprocess.TimeoutExpired) as exc:
        return 3, f"{type(exc).__name__}: {exc}"


def _json_tail(out: str) -> dict:
    """The LAST JSON object in a stream that may carry log noise after it.

    `json.loads` on `{...}\ntrailer` raises, and the old retry walked to the next
    `{` — which does not exist — so a codeintel payload printed before a trailing
    warning parsed as `{}` and the balance read `None`. raw_decode consumes
    exactly one document and ignores what follows.
    """
    decoder = json.JSONDecoder()
    found: dict = {}
    idx = out.find("{")
    while idx != -1:
        try:
            obj, end = decoder.raw_decode(out[idx:])
        except ValueError:
            idx = out.find("{", idx + 1)
            continue
        if isinstance(obj, dict):
            found = obj
        idx = out.find("{", idx + end)
    return found


def _capped(text: str) -> str:
    """Cap a rail detail at 300 chars while NAMING what was dropped."""
    if len(text) <= 300:
        return text
    omitted = len(text) - 300
    return f"{text[:300]} (+{omitted} chars omitted)"


def _angle_ids(payload: dict) -> str:
    """Failing/unknown/starved row ids from an angles-harness JSON payload."""
    ids: list[str] = []
    for key in ("failures", "failed", "unknown", "unknown_rows",
                "cannot_measure", "unreachable"):
        item = payload.get(key)
        if isinstance(item, list):
            ids += [str(x) for x in item if isinstance(x, (str, int))]
        elif isinstance(item, str):
            ids.append(item)
    for key in ("rows", "results", "gates"):
        for item in payload.get(key) or []:
            if not isinstance(item, dict):
                continue
            status = str(item.get("verdict") or item.get("status") or "")
            if status and status.upper() not in ("PASS", "OK"):
                # `feature/angle`: the tiered harness rows carry both and no `id`,
                # so a red used to name the FEATURE only ("archive-search") and
                # lose the angle - un-actionable in a landing receipt.
                ident = (item.get("id") or item.get("row_id") or item.get("row")
                         or item.get("name")
                         or (f"{item.get('feature')}/{item.get('angle')}"
                             if item.get("feature") and item.get("angle") else item.get("feature")))
                if ident:
                    ids.append(str(ident))
    joined = ", ".join(dict.fromkeys(ids))
    return _capped(joined)


def _angle_detail(script: str, rc: int, out: str, payload: dict) -> str:
    """Name the rows the rail could not judge, or the child's last words without JSON.

    MEASURED 2026-11-27: the 336-row table starved 50 rows at ``--budget 700`` and
    the gate printed ``rc=3 (no row ids in JSON)`` because the starved names live
    under ``unreachable``, which ``_angle_ids`` did not read -- a refusal naming
    nothing. A child killed at the process ceiling prints no JSON at all; its own
    last line is the only evidence of why the rail could not be judged.
    """
    ids = _angle_ids(payload)
    if ids:
        return f"{script}; bad rows: {ids}"
    if payload:
        return f"{script}; rc={rc} (no row ids in JSON)"
    tail = (out or "").strip().splitlines()
    last = tail[-1] if tail else "no output"
    return f"{script}; rc={rc} ({last})"


def _angles_budget_ok(value: float) -> bool:
    """A rail budget must clear the measured wall with headroom, not merely differ."""
    return (value >= ANGLES_MEASURED_WALL_S * ANGLES_MIN_HEADROOM
            and value > RETIRED_ANGLES_BUDGET_S)


def _angles_args() -> tuple[str, ...]:
    """The table and the MEASURED total budget; selfcheck pins both numbers."""
    return ("--file", os.path.join("harness", "angulos.tsv"),
            "--budget", str(ANGLES_BUDGET_S), "--json")


def _budget_tier_args(tier: str) -> tuple[str, ...]:
    """The one vendored budget rail, with the tier chosen by the caller."""
    return ("run", "--repo", ".", "--label", "gate",
            "--tier", tier, "--gate", "--no-record")


def _codeintel_args() -> list[str]:
    # supervise() CANNOT-MEASURE without a declared wall; this flag is the fix,
    # never a defaulted balance number.
    return ["health", ".", "--panorama", "--json", "--deadline",
            str(CODEINTEL_DEADLINE_S)]


def _codeintel_module_root() -> str | None:
    """The codeintel package's parent dir, for a `-m` child that cannot import it."""
    try:
        spec = importlib.util.find_spec("codeintel")
    except (ImportError, ValueError):
        return None
    if not spec or not spec.origin:
        return None
    return os.path.dirname(os.path.dirname(os.path.abspath(spec.origin)))


def _codeintel_candidates(include_module: bool = True) -> list[tuple[str, list[str]]]:
    args = _codeintel_args()
    candidates = [("codeintel binary", ["codeintel", *args])]
    if include_module:
        candidates.append(("python -m codeintel", [sys.executable, "-m", "codeintel", *args]))
    return candidates


def _codeintel_env() -> dict[str, str]:
    env = os.environ.copy()
    root = _codeintel_module_root()
    if root:
        paths = [p for p in env.get("PYTHONPATH", "").split(os.pathsep) if p]
        if root not in paths:
            paths.insert(0, root)
        env["PYTHONPATH"] = os.pathsep.join(paths)
    return env


def _codeintel_read(env: dict[str, str] | None = None,
                    include_module: bool = True,
                    commands: list[tuple[str, list[str]]] | None = None) -> tuple[dict, str, str]:
    """Try each detectable producer; never turn a missing producer into a number."""
    errors: list[str] = []
    for producer, cmd in (commands if commands is not None
                          else _codeintel_candidates(include_module)):
        try:
            proc = subprocess.run(cmd, cwd=ROOT, capture_output=True, text=True,
                                  encoding="utf-8", errors="replace",
                                  timeout=CODEINTEL_TIMEOUT_S, env=env,
                                  creationflags=CREATE_NO_WINDOW, startupinfo=_SI)
        except (OSError, subprocess.TimeoutExpired) as exc:
            errors.append(f"{producer}: {type(exc).__name__}: {exc}")
            continue
        payload = _json_tail((proc.stdout or "") + (proc.stderr or ""))
        if isinstance(payload.get("balance_score"), (int, float)):
            return payload, "", producer
        # A typed refusal is evidence of NO score, never a score of zero: let the
        # next candidate speak, and name every refusal if none has a number.
        reason = payload.get("error") or payload.get("kind") or \
            f"rc={proc.returncode} with no balance_score"
        errors.append(f"{producer}: {reason}")
    return {}, "; ".join(errors), ""


def _balance_row(payload: dict, error: str, producer: str, elapsed: float,
                 required: set[str]) -> dict:
    balance = payload.get("balance_score") if payload else None
    if not isinstance(balance, (int, float)):
        reason = error or "no balance_score in producer payload"
        return _row("codeintel_balance", "CANNOT-RUN", 3,
                    f"codeintel health; {reason}", elapsed, required)
    ok = balance >= MIN_BALANCE
    return _row("codeintel_balance", "PASS" if ok else "REFUSED", 0 if ok else 2,
                f"codeintel health ({producer}); balance_score={balance} (floor {MIN_BALANCE})",
                elapsed, required)

def _executed(row: dict) -> bool:
    """Did this row spend a rail judgement, rather than being skipped?

    `SKIPPED` / `SKIPPED-OPT-IN` rows record an operator's intent; every other
    verdict (`PASS`, `REFUSED`, `CANNOT-RUN`, `NOT-APPLICABLE`) came from a real
    child or a typed rail refusal.
    """
    return row.get("measured") not in ("SKIPPED", "SKIPPED-OPT-IN")


def _measured(rc: int) -> str:
    """Rail exit codes: 0 green, 1/2 gate refused, 3 could not be judged.

    benchmark_history.py and feature_map_sync.py both use rc 1 for a red gate;
    treating that as CANNOT-RUN would hide the difference from a missing tool.
    """
    if rc == 0:
        return "PASS"
    return "REFUSED" if rc in (1, 2) else "CANNOT-RUN"


def _measured_rc(measured: str, required: bool) -> int:
    """The one property this wrapper adds: a red rail can never be a green gate."""
    if not required or measured == "PASS":
        return 0
    if measured in ("SKIPPED", "SKIPPED-OPT-IN"):
        # A skipped rail is not a red measurement, but a required one that never
        # ran cannot be judged, so it fails closed with the missing-rail code.
        return 3
    return 3 if measured == "CANNOT-RUN" else 2


def _verdict(measured: str, required: bool) -> str:
    if required or measured == "PASS":
        return measured
    return "NOT-APPLICABLE"


def _unknown_require(names: list[str]) -> list[str]:
    return [n for n in names if n not in ALL_RAILS]


def _row(gate: str, measured: str, rc: int, detail: str, s: float,
         required: set[str]) -> dict:
    req = gate in required
    return {"gate": gate, "rc": rc, "measured": measured,
            "verdict": _verdict(measured, req), "required": req,
            "detail": detail, "s": round(s, 2)}


def run(required: set[str], meta_only: bool) -> tuple[int, list[dict]]:
    rows: list[dict] = []

    # Three budget tiers run through the SAME vendored rail; `e2e` is opt-in
    # because it drives a browser. An unrequested tier still prints a verdict,
    # so an omitted rail can never be mistaken for a PASS.
    for tier in ("basic", "subsystem", "e2e"):
        gate = f"budgets:{tier}"
        if tier == "e2e" and gate not in required:
            rows.append(_row(gate, "SKIPPED-OPT-IN", 0,
                             "opt-in rail; pass --add budgets:e2e", 0.0, required))
            continue
        if meta_only:
            rows.append(_row(gate, "SKIPPED", 0, "skipped by --meta-only", 0.0,
                             set()))  # explicitly skipped, never a silent pass
            continue
        script = os.path.join(RAILS, "benchmark_history.py")
        t0 = time.perf_counter()
        if not os.path.isfile(script):
            row = _row(gate, "CANNOT-RUN", 3, f"{script}: MISSING rail script", 0.0, required)
        else:
            rc, out = _py(script, *_budget_tier_args(tier))
            payload = _json_tail(out)
            detail = "; ".join(payload.get("failures") or [])[:300] or f"{len(payload.get('results') or [])} row(s)"
            row = _row(gate, _measured(rc),
                       rc, f"{script}; {detail}", time.perf_counter() - t0, required)
        rows.append(row)

    for gate, name, args in (("feature_map", "feature_map_sync.py", ("--repo", ".", "--gate")),
                             ("loop_friction", "loop_friction_audit.py", ("measure", "--repo", ".", "--gate"))):
        if meta_only:
            rows.append(_row(gate, "SKIPPED", 0, "skipped by --meta-only", 0.0,
                             set()))  # every rail skipped, never a silent pass
            continue
        script = os.path.join(RAILS, name)
        t0 = time.perf_counter()
        if not os.path.isfile(script):
            rows.append(_row(gate, "CANNOT-RUN", 3, f"{script}: MISSING rail script",
                             time.perf_counter() - t0, required))
            continue
        rc, out = _py(script, *args)
        payload = _json_tail(out)
        if gate == "feature_map":
            detail = _capped("; ".join(str(p) for p in (payload.get("problems") or []))) or payload.get("verdict", "")
        else:
            open_rows = [f.get("id") for f in (payload.get("frictions") or []) if f.get("status") == "OPEN"]
            detail = _capped(f"{len(open_rows)} OPEN: " + ", ".join(open_rows)) if open_rows else payload.get("verdict", "")
        rows.append(_row(gate, _measured(rc),
                         rc, f"{script}; {detail}", time.perf_counter() - t0, required))

    if meta_only:
        rows.append(_row("codeintel_balance", "SKIPPED", 0, "skipped by --meta-only",
                         0.0, set()))  # no external producer is launched
    else:
        t0 = time.perf_counter()
        payload, error, producer = _codeintel_read(env=_codeintel_env())
        rows.append(_balance_row(payload, error, producer,
                                 time.perf_counter() - t0, required))

    script = os.path.join(ROOT, "scripts", "angles-harness.py")
    if meta_only:
        rows.append(_row("angles", "SKIPPED", 0, "skipped by --meta-only", 0.0,
                         set()))  # a meta-only run executes no rail child
        return max((_measured_rc(r["measured"], r["required"]) for r in rows),
                   default=3), rows
    t0 = time.perf_counter()
    if not os.path.isfile(script):
        rows.append(_row("angles", "CANNOT-RUN", 3, f"{script}: MISSING rail script",
                         time.perf_counter() - t0, required))
    else:
        # The table has 336 executable rows across 14 features (24 each); 98 of
        # them serialise on `scripts/heavy-lock.mjs`. MEASURED 2026-11-27: boot/
        # ran 24 rows in 44.10 s under the ceiling (1.84 s/row) and four named
        # locked rows cost 13.05 / 16.70 / 18.17 / 19.12 s. A 336-row full pass
        # finished in 1395.25 s, but that budget starved named rows in the real
        # verify run (req 1800.56 s). MEASURED 2026-11-28: 344 rows under
        # watcher --cpu 20 --single --io very-low finished in 1505.8 s with zero
        # starved rows, so the 2400 s budget / 2700 s ceiling above are that
        # measurement plus >= 50% headroom; a real starvation is still named.
        rc, out = _py(script, *_angles_args(), timeout=ANGLES_CEILING_S)
        payload = _json_tail(out)
        detail = _angle_detail(script, rc, out, payload)
        rows.append(_row("angles", _measured(rc),
                         rc, detail, time.perf_counter() - t0, required))

    return max((_measured_rc(r["measured"], r["required"]) for r in rows), default=3), rows


def _zero_rails_ran(rows: list[dict]) -> bool:
    """True when every row recorded a skip, so the gate judged no rail at all."""
    return not rows or not any(_executed(r) for r in rows)


def _selfcheck() -> None:
    # Both directions: required red changes rc, non-required red does not.
    assert _measured_rc("REFUSED", True) == 2
    assert _measured(0) == "PASS" and _measured(1) == "REFUSED"
    assert _measured(2) == "REFUSED" and _measured(3) == "CANNOT-RUN"
    assert _measured_rc("CANNOT-RUN", True) == 3
    assert _measured_rc("CANNOT-RUN", False) == 0
    assert _measured_rc("REFUSED", False) == 0
    for measured in ("REFUSED", "CANNOT-RUN", "CANNOT-MEASURE"):
        assert _measured_rc(measured, True) != 0
    assert _verdict("REFUSED", False) == "NOT-APPLICABLE"
    assert _verdict("PASS", False) == "PASS"
    assert _verdict("REFUSED", True) == "REFUSED"
    assert _unknown_require(["nonsense"]) == ["nonsense"]
    assert _unknown_require(["angles", "budgets:basic"]) == []
    # One contract, three surfaces: gate constants, docs and verify.ps1 STEP 1.
    assert CI_RAILS == ("budgets:basic", "feature_map", "angles")
    assert set(CI_RAILS) <= set(ALL_RAILS)
    assert "budgets:e2e" in ALL_RAILS and "budgets:e2e" not in DEFAULT_RAILS
    assert _unknown_require(["budgets:e2e"]) == []
    e2e_args = _budget_tier_args("e2e")
    assert e2e_args[e2e_args.index("--tier") + 1] == "e2e"
    assert "--gate" in e2e_args and "--no-record" in e2e_args
    assert _verdict("SKIPPED-OPT-IN", False) == "NOT-APPLICABLE"
    assert _measured_rc("SKIPPED-OPT-IN", True) == 3
    # A required rail that was explicitly skipped is unjudgeable, never green.
    assert _measured_rc("SKIPPED", True) == 3
    assert _executed({"measured": "SKIPPED"}) is False
    assert _executed({"measured": "SKIPPED-OPT-IN"}) is False
    assert _executed({"measured": "PASS"}) is True
    assert _executed({"measured": "CANNOT-RUN"}) is True
    # An empty rail list and an all-skip list are the same defect: no judgement.
    assert _zero_rails_ran([])
    assert _zero_rails_ran([{"measured": "SKIPPED"}, {"measured": "SKIPPED-OPT-IN"}])
    assert not _zero_rails_ran([{"measured": "SKIPPED"}, {"measured": "PASS"}])
    assert _angle_ids({"rows": [{"id": "r1", "verdict": "FAIL"}], "unknown": ["u2"]}) == "u2, r1"
    assert _angle_ids({"rows": [{"id": "r1", "verdict": "PASS"}]}) == ""
    assert _angle_ids({"unreachable": ["f/A1", "g/A2"]}) == "f/A1, g/A2"
    assert _angle_detail("s", 3, "{}", {"unreachable": ["f/A1"]}) == "s; bad rows: f/A1"
    assert _angle_detail("s", 3, f"TimeoutExpired: {ANGLES_CEILING_S}s", {}) == f"s; rc=3 (TimeoutExpired: {ANGLES_CEILING_S}s)"
    # A child killed at the ceiling may have printed partial prose but no JSON;
    # the last line is the only evidence of which row it was running.
    truncated = "PASS boot/A1\nbooting channel-discovery/A7; lock queued"
    assert _angle_detail("s", 3, truncated, {}) == "s; rc=3 (booting channel-discovery/A7; lock queued)"
    args = _angles_args()
    assert args[args.index("--budget") + 1] == str(ANGLES_BUDGET_S) == "2400"
    assert os.path.join("harness", "angulos.tsv") in args
    assert ANGLES_CEILING_S > ANGLES_BUDGET_S and ANGLES_CEILING_S - ANGLES_BUDGET_S == 300
    assert ANGLES_CEILING_S == 2700
    # Negative arm: the retired 1800 s budget starved named rows in the real
    # verify run at req 1800.56 s. It must be REFUSED by the headroom check,
    # and the pinned budget must be based on the measured 1505.8 s wall.
    assert not _angles_budget_ok(RETIRED_ANGLES_BUDGET_S)
    assert not _angles_budget_ok(1800)
    assert _angles_budget_ok(ANGLES_BUDGET_S)
    assert _capped("short") == "short"
    assert _capped("x" * 305).endswith("(+5 chars omitted)")
    assert _json_tail('noise\n{"a": 1}\ntrailer')["a"] == 1
    assert _json_tail('{"a": 1}\n{"b": 2}')["b"] == 2
    assert _json_tail("nothing here") == {}
    assert _codeintel_args()[-1] == str(CODEINTEL_DEADLINE_S) == "30.0"
    assert [p for p, _ in _codeintel_candidates()] == ["codeintel binary", "python -m codeintel"]
    req = {"codeintel_balance"}
    measured_bad = _balance_row({"balance_score": 37}, "", "codeintel binary", 0.0, req)
    assert measured_bad["verdict"] == "REFUSED" and "37" in measured_bad["detail"]
    measured_good = _balance_row({"balance_score": 55}, "", "python -m codeintel", 0.0, req)
    assert measured_good["verdict"] == "PASS" and "55" in measured_good["detail"]
    refusal = _balance_row({}, "codeintel binary: health_supervise_refusal", "", 0.0, req)
    assert refusal["verdict"] == "CANNOT-RUN" and "health_supervise_refusal" in refusal["detail"]
    # A PATH-only arm is not a reliable absence proof on Windows (CreateProcess
    # still found codeintel.exe with PATH=""), so name two producers that cannot
    # exist and require BOTH refusals in the detail.
    blocked_env = dict(os.environ)
    blocked_env["PATH"] = ""
    missing = [("codeintel binary", ["vr-no-such-codeintel-binary", *_codeintel_args()]),
               ("python -m codeintel", [sys.executable, "-m", "vr_no_such_codeintel_module",
                                        *_codeintel_args()])]
    blocked, blocked_error, _ = _codeintel_read(env=blocked_env, commands=missing)
    assert not blocked and "codeintel binary" in blocked_error, blocked_error
    assert "python -m codeintel" in blocked_error and "Error" in blocked_error, blocked_error
    assert _balance_row(blocked, blocked_error, "", 0.0, req)["verdict"] == "CANNOT-RUN"
    assert all(os.path.isfile(os.path.join(RAILS, n + ".py")) for n in
               ("benchmark_history", "feature_map_sync", "loop_friction_audit"))
    print("revival-gate selfcheck: ok")


KNOWN_FLAGS = ("--selfcheck", "--meta-only", "--json", "--help", "-h", "--repo", "--require", "--add")


def main(argv: list[str]) -> int:
    # A gate that RUNS when asked for its usage is a defect: measured
    # 2026-11-26, `revival-gate.py --help` spent 26 s executing all five rails
    # and printed a verdict instead of the flags.
    global ROOT, RAILS
    names: list[str] | None = None
    extra: list[str] = []
    if "--add" in argv:
        # `--add` EXTENDS the default set; `--require` REPLACES it. A caller that
        # wants the cheap rails plus one expensive tier must not restate the list,
        # because a restated list silently drops every rail added later.
        i = argv.index("--add")
        if i + 1 >= len(argv) or argv[i + 1].startswith("--"):
            print("refused: --add needs a comma-separated rail list")
            return 3
        extra = [n.strip() for n in argv[i + 1].split(",") if n.strip()]
        if not extra:
            print("refused: --add needs at least one rail name")
            return 3
        del argv[i:i + 2]
    if "--require" in argv:
        i = argv.index("--require")
        if i + 1 >= len(argv) or argv[i + 1].startswith("--"):
            print("refused: --require needs a comma-separated rail list")
            return 3
        names = [n.strip() for n in argv[i + 1].split(",") if n.strip()]
        if not names:
            print("refused: --require needs at least one rail name")
            return 3
        del argv[i:i + 2]
    if "--repo" in argv:
        i = argv.index("--repo")
        if i + 1 >= len(argv) or argv[i + 1].startswith("--"):
            print("refused: --repo needs a path")
            return 3
        ROOT = os.path.abspath(argv[i + 1])
        RAILS = os.path.join(ROOT, "harness", "rails")
        del argv[i:i + 2]
    unknown = [a for a in argv if a not in KNOWN_FLAGS]
    if unknown or any(a in ("--help", "-h") for a in argv):
        print("usage: revival-gate.py [--repo PATH] [--json] [--meta-only] [--selfcheck] "
              "[--require LIST] [--add LIST]")
        print(f"  rails: {', '.join(ALL_RAILS)}")
        print(f"  default: {', '.join(DEFAULT_RAILS)}")
        print(f"  CI: {', '.join(CI_RAILS)}")
        print("  rc 0 every required rail green · 2 required REFUSED · 3 required CANNOT-RUN / unknown --require")
        if unknown:
            print(f"refused: unknown argument(s) {unknown}")
            return 3
        return 0
    if extra:
        names = sorted(set(names or DEFAULT_RAILS) | set(extra))
    missing = _unknown_require(names or [])
    if missing:
        print(f"REFUSED unknown-rails: {', '.join(missing)} (known: {', '.join(ALL_RAILS)})")
        if "--json" in argv:
            print(json.dumps({"rc": 3, "error": "unknown --require rail(s)", "names": missing}))
        return 3
    meta_only = "--meta-only" in argv
    if meta_only and names and any(n.startswith("budgets:") for n in names):
        print("REFUSED --require budgets:<tier> with --meta-only: that rail is not run")
        return 3
    if "--selfcheck" in argv:
        _selfcheck()
        return 0
    required = set(names) if names is not None else set(DEFAULT_RAILS)
    rc, rows = run(required, meta_only)
    # `--meta-only` can spend every rail as a skip, and a require-list of only
    # opt-in rails can do the same. A run that executed nothing has no verdict
    # to publish: rc 3 CANNOT-RUN / NO-RAILS-RAN, naming the flag that caused it.
    zero_ran = _zero_rails_ran(rows)
    if zero_ran:
        rc = 3
    if "--json" in argv:
        payload = {"rc": rc, "gates": rows}
        if zero_ran:
            payload["verdict"] = "CANNOT-RUN"
            payload["reason"] = "NO-RAILS-RAN"
            payload["caused_by"] = "--meta-only" if meta_only else "no executable rail selected"
        print(json.dumps(payload, indent=1))
    else:
        for row in rows:
            print(f"{row['verdict']:<14} {row['gate']:<20} {'req' if row['required'] else 'opt':<3} "
                  f"{row['s']:>6.2f}s  {row['detail']}")
        if zero_ran:
            print("revival-gate: CANNOT-RUN NO-RAILS-RAN "
                  f"(rc {rc}; caused by {'--meta-only' if meta_only else 'no executable rail selected'}; "
                  f"required: {', '.join(sorted(required))})")
        else:
            print(f"revival-gate: {'GREEN' if rc == 0 else ('REFUSED' if rc == 2 else 'CANNOT-RUN')} "
                  f"(rc {rc}; required: {', '.join(sorted(required))})")
    return rc


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
