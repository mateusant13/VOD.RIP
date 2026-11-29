#!/usr/bin/env python3
"""Real, cheap arms for the `live-preview/*` rows of harness/angulos.tsv.

Every arm checks an observable product surface: a pytest/vitest file, the live
app over loopback, or the built asset the owner's tab actually loads. `--wrong`
runs the SAME arm against a known failing input (wrong path, wrong selector,
untranslated key, bogus plan row) and must NOT satisfy the positive predicate.

A row that cannot reach the app prints CANNOT-MEASURE and exits 4; the harness
counts that as a named absence, never as a green.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sys
import shutil
import tempfile
import time
import urllib.error
import urllib.request
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(Path(__file__).resolve().parent / "lib"))
from hidden_exec import run as hidden_run  # noqa: E402

BASE = f"http://127.0.0.1:{os.environ.get('VODRIP_PORT', '7897')}"
SCRATCH_KEYS = ("VODRIP_ARCHIVE_DB", "VODRIP_APP_DATA", "VODRIP_DATA_DIR", "VODRIP_CACHE_DIR")

SCRATCH_ROOT_ENV = "VODRIP_ANGLES_SCRATCH"


def scratch_root() -> str:
    """Pick an explicit scratch volume with measured room; never trust TMP alone.

    MEASURED 2026-11-28: the rail's default `G:\\Temp` filled during pytest arms
    and ENOSPC rows were judged FAIL although the product never ran. Choose the
    roomiest directory already present; a lane can force one with the env key.
    """
    local = os.environ.get("LOCALAPPDATA")
    candidates = (os.environ.get(SCRATCH_ROOT_ENV), os.environ.get("TMPDIR"),
                  os.environ.get("TEMP"), os.environ.get("TMP"), tempfile.gettempdir(),
                  str(Path(local) / "Temp") if local else "")
    best, free_best, seen = "", -1, set()
    for name in candidates:
        if not name:
            continue
        path = Path(name)
        key = str(path).lower()
        if key in seen or not path.is_dir():
            continue
        seen.add(key)
        try:
            free = shutil.disk_usage(path).free
        except OSError:
            continue
        if free > free_best:
            free_best, best = free, str(path)
    if not best:
        raise RuntimeError(f"no scratch directory with free space; set {SCRATCH_ROOT_ENV}")
    return best

# angle -> (pytest file, expected `N passed`, -k selector or "")
PYTEST_ARMS = {
    "A5-freeze-then-thaw": ("test_live_edge_frozen.py", 2, "flagged_once or clears_the_flag"),
    "A9-stale-cache": ("test_live_stale_rung_hedges_its_refresh.py", 2, ""),
    "A11-absent-dependency": ("test_live_upcoming_no_egress.py", 3, ""),
    "A13-restart-recovery": ("test_live_status_persisted_cache.py", 6, ""),
    "A14-config-change": ("test_live_entry_ttl_is_not_the_master_ttl.py", 9, ""),
    "A16-resource-ceiling": ("test_preview_rate_ceiling.py", 3, ""),
    "A17-silent-failure": ("test_live_preview_ux_guard.py", 2,
                           "status_reports_live_upstream_error or status_healthy_live_session_has_empty_error"),
    "A21-data-growth": ("test_preview_session_restore_cap.py", 2,
                        "restore_trims_to_the_cap or sweeper_enforces_the_cap"),
    "A22-error-path-degradation": ("test_live_preview_ux_guard.py", 2,
                                   "prewarm_failure_is_recorded or status_drops_a_hard_403"),
    "A23-idempotency-ordering": ("test_live_dedupe_stable_key.py", 2, ""),
}

# angle -> (vitest file, expected `N passed`, -t selector or "")
VITEST_ARMS = {
    "A4-pause-resume": ("src/components/LivePlayerPopup.test.tsx", 1,
                        "stays visible while paused and resumes hiding after unpause"),
    "A6-repeated-toggle": ("src/components/LivePlayerPopup.test.tsx", 4, "fullscreen"),
    "A7-seek-jump": ("src/components/LivePlayerPopup.railSeek.test.ts", 17, ""),
    "A8-source-switch": ("src/components/LivePlayerPopup.test.tsx", 1, "filter chips"),
}

CUSTOM_ARMS = {
    "A3-steady-state-decay", "A15-language-locale", "A18-mock-vs-real", "A19-dead-unwired-branch",
    "A20-doc-vs-code", "A24-owner-surface-parity",
}


class Unreachable(Exception):
    """A fresh connection never reached the app: no claim may be made."""


def fetch(path: str, headers: dict | None = None, timeout: float = 8.0):
    req = urllib.request.Request(BASE + path, headers=headers or {})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.status, resp.read(), resp.headers
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read(), exc.headers
    except (urllib.error.URLError, OSError, TimeoutError) as exc:
        raise Unreachable(f"{BASE + path}: {type(exc).__name__}: {exc}") from exc


def health() -> None:
    """Two bounded attempts: a stalled box is CANNOT-MEASURE, not a red."""
    last = "no attempt"
    for _ in range(2):
        try:
            status, body, _ = fetch("/api/health", timeout=8.0)
            if status == 200 and b'"ok":true' in body:
                return
            last = f"status={status} body={body[:80]!r}"
        except Unreachable as exc:
            last = str(exc)
    raise Unreachable(last)


def command(args: list[str], env: dict, timeout: float = 180.0):
    proc = hidden_run(args, cwd=REPO, env=env, capture_output=True,
                      text=True, errors="replace", timeout=timeout)
    return proc.returncode, (proc.stdout or "") + (proc.stderr or "")


def vitest_binary() -> str:
    """Linked worktrees have no node_modules; borrow the primary checkout's.

    No junction is created (a junction is what makes a worktree impossible to
    move), and the test files still come from THIS worktree via cwd=REPO.
    """
    local = REPO / "node_modules/vitest/vitest.mjs"
    if local.exists():
        return str(local)
    proc = hidden_run(["git", "-C", str(REPO), "rev-parse", "--path-format=absolute",
                       "--git-common-dir"], capture_output=True, text=True,
                      errors="replace", timeout=15)
    if proc.returncode == 0:
        shared = Path(proc.stdout.strip()).parent / "node_modules/vitest/vitest.mjs"
        if shared.exists():
            return str(shared)
    return str(local)


def pytest_arm(name: str, env: dict, wrong: bool):
    file, count, selector = PYTEST_ARMS[name]
    args = [sys.executable, "-m", "pytest", f"backend/tests/{file}", "-q"]
    args += ["-k", "__no_such_test__" if wrong else selector] if selector else []
    if wrong and not selector:
        args += ["--collect-only", "-q", "-k", "__no_such_test__"]
    rc, out = command(args, env)
    summary = re.search(r"\b(\d+) passed\b", out)
    truth = rc == 0 and summary is not None and int(summary.group(1)) == count
    tail = "" if rc == 0 else " tail=" + re.sub(r"\s+", " ", out[-400:])
    return truth, f"rc={rc} summary={(summary.group(0) if summary else 'none')} file={file}{tail}"


def vitest_arm(name: str, env: dict, wrong: bool):
    file, count, selector = VITEST_ARMS[name]
    runner = vitest_binary()
    base = ["node", runner, "run", "--config", "scripts/vitest-shared.config.mjs", file]
    args = base + ["-t", "__no_such_test__" if wrong else selector] if selector else base
    rc, out = command(args, env, timeout=240.0)
    summary = re.search(r"\bTests\s+(\d+) passed\b", out)
    truth = rc == 0 and summary is not None and int(summary.group(1)) == count
    tail = "" if rc == 0 else " tail=" + re.sub(r"\s+", " ", out[-400:])
    return truth, f"rc={rc} summary={(summary.group(0) if summary else 'none')} file={file}{tail}"


def steady_arm(env: dict, wrong: bool):
    del env
    health()
    path = "/api/preview/cache/stats/definitely-not-a-route" if wrong else "/api/preview/cache/stats"
    samples: list[float] = []
    identity = None
    for _ in range(20):
        t0 = time.perf_counter()
        status, body, _ = fetch(path, timeout=8.0)
        samples.append((time.perf_counter() - t0) * 1000)
        if wrong:
            if status == 200:
                return True, f"wrong path answered status={status}, so the negative arm cannot fail"
            continue
        if status != 200:
            return False, f"status={status}"
        row = json.loads(body)
        if not (0 <= row["cache_bytes"] <= row["ceiling_bytes"] and row["over_ceiling_sessions"] == 0):
            return False, f"cache invariant broken: {body[:200]!r}"
        identity = (row["sessions"], row["live_sessions"])
    p95 = sorted(samples)[18]
    return not wrong, f"samples=20 p95_ms={p95:.1f} max_ms={max(samples):.1f} identity={identity}"


def dict_keys(section: str) -> set[str]:
    return {m[1] for m in re.findall(r"^\s*(['\"])(.*?)\1\s*:\s*(['\"])(.*?)\3", section, re.M)}


def locale_arm(env: dict, wrong: bool):
    del env
    text = (REPO / "src/i18n.tsx").read_text(encoding="utf-8")
    source = (REPO / "src/components/LivePlayerPopup.tsx").read_text(encoding="utf-8")
    pt = dict_keys(text[text.index("const ptBR:"):text.index("const es:")])
    es = dict_keys(text[text.index("const es:"):text.index("export const DICTS")])
    literals = {m[1] for m in re.findall(
        r"(?<![A-Za-z0-9_$.])t\(\s*(['\"])((?:\\.|(?!\1)[^\\])*)\1", source)}
    keys = (["Channel not found"] if wrong else [
        "Live playback failed — try again", "Failed to start live stream",
        "Live session is taking too long to start", "Loading live stream…",
        "Retry this live stream"])
    missing = [k for k in keys if k not in pt or k not in es or k not in literals]
    truth = not missing
    return truth, f"keys={len(keys)} pt={len(pt)} es={len(es)} missing={missing}"


def mock_real_arm(env: dict, wrong: bool):
    args = [sys.executable, "-m", "pytest", "backend/tests/test_preview_live_single_flight.py", "-q"]
    if wrong:
        args += ["-k", "__no_such_test__"]
    rc, out = command(args, env)
    summary = re.search(r"\b(\d+) passed\b", out)
    mocked = rc == 0 and summary is not None and int(summary.group(1)) == 3
    health()
    try:
        status, body, _ = fetch("/api/preview/cache/stats" if not wrong
                                else "/api/preview/cache/stats/nope", timeout=8.0)
    except Unreachable:
        raise
    real = status == 200 and b'"sessions":' in body
    truth = mocked and real
    return truth, f"mocked={mocked} ({summary.group(0) if summary else 'none'}) real_status={status}"


def wiring_arm(env: dict, wrong: bool):
    del env
    health()
    status, body, _ = fetch("/openapi.json", timeout=10.0)
    if status != 200:
        return False, f"openapi status={status}"
    paths = json.loads(body).get("paths", {})
    wanted = ["/api/preview/live", "/api/preview/live/rotate/{session_id}",
              "/api/preview/hls/{session_id}/master.m3u8"]
    if wrong:
        wanted = ["/api/preview/live/definitely-not-wired"]
    routes = [p for p in wanted if p not in paths]
    frontend = (REPO / "src/components/LivePlayerPopup.tsx").read_text(encoding="utf-8")
    callers = [p for p in wanted if p.split("{")[0].rstrip("/") not in frontend]
    truth = not routes and not callers
    return truth, f"wanted={len(wanted)} missing_routes={routes} missing_callers={callers}"


def doc_code_arm(env: dict, wrong: bool):
    rc, plan = command(["node", "scripts/verify-live-preview-3s.mjs", "--no-browser"], env, timeout=60.0)
    if rc != 0:
        return False, f"plan rc={rc}"
    arms = ["live#1", "live#1:waterfall", "live#1:hold", "live#1:buffer"]
    if wrong:
        arms.append("live#1:not-a-real-arm")
    plan_line = next((line for line in plan.splitlines() if "arms this file pushes" in line), "")
    source = (REPO / "scripts/verify-live-preview-3s.mjs").read_text(encoding="utf-8")
    missing = [a for a in arms if a not in plan_line or not re.search(
        r"(?:line|captureLine|printLedger|waterfallLine)\(\s*['\"]" + re.escape(a) + r"['\"]", source)]
    truth = not missing
    return truth, f"arms={len(arms)} undocumented_or_unwired={missing}"


def owner_parity_arm(env: dict, wrong: bool):
    del env
    health()
    status, served_html, _ = fetch("/", timeout=10.0)
    if status != 200:
        return False, f"root status={status}"
    served = re.search(r"/assets/index-[^\"'\s]+\.js", served_html.decode("utf-8", "replace"))
    if not served:
        return False, "the served page names no built index bundle"
    path = "/assets/index-not-a-real.js" if wrong else served.group(0)
    status, body, _ = fetch(path, timeout=25.0)
    markers = (b"data-live-popup", b"preview/live", b"liveSyncDuration")
    found = [m.decode("ascii") for m in markers if m in body]
    truth = status == 200 and len(found) == len(markers)
    return truth, f"asset={path} status={status} bytes={len(body)} markers={found}"


CUSTOM = {
    "A3-steady-state-decay": steady_arm,
    "A15-language-locale": locale_arm,
    "A18-mock-vs-real": mock_real_arm,
    "A19-dead-unwired-branch": wiring_arm,
    "A20-doc-vs-code": doc_code_arm,
    "A24-owner-surface-parity": owner_parity_arm,
}


def selfcheck() -> int:
    assert set(PYTEST_ARMS) | set(VITEST_ARMS) | set(CUSTOM_ARMS) == set(CUSTOM) | set(PYTEST_ARMS) | set(VITEST_ARMS)
    assert len(PYTEST_ARMS) + len(VITEST_ARMS) + len(CUSTOM) == 20, "every hole needs an arm"
    assert dict_keys("  'a': 'b',\n  \"c\": \"d\",\n") == {"a", "c"}
    assert "live#1:hold" in "arms this file pushes: live#1, live#1:hold"
    root = scratch_root()
    assert Path(root).is_dir() and shutil.disk_usage(root).free > 0, root
    with tempfile.TemporaryDirectory(prefix="angles-scratch-arm-", dir=root) as probe:
        assert Path(probe).is_dir() and str(probe).startswith(root), probe
    print(f"angles-live-preview selfcheck: ok (20 arms, scratch dir={root})")
    return 0


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("arm", nargs="?", choices=sorted(set(CUSTOM) | set(PYTEST_ARMS) | set(VITEST_ARMS)))
    ap.add_argument("--wrong", action="store_true", help="run the failing sibling; must NOT print PASS")
    ap.add_argument("--selfcheck", action="store_true")
    args = ap.parse_args(argv)
    if args.selfcheck:
        return selfcheck()
    if not args.arm:
        ap.error("an arm is required unless --selfcheck is given")
    with tempfile.TemporaryDirectory(prefix="angles-live-preview-", dir=scratch_root()) as tmp:
        env = os.environ.copy()
        for key in SCRATCH_KEYS:
            env[key] = str(Path(tmp) / key.lower())
        try:
            if args.arm in CUSTOM:
                truth, detail = CUSTOM[args.arm](env, args.wrong)
            elif args.arm in PYTEST_ARMS:
                truth, detail = pytest_arm(args.arm, env, args.wrong)
            else:
                truth, detail = vitest_arm(args.arm, env, args.wrong)
        except Unreachable as exc:
            print(f"CANNOT-MEASURE {args.arm}: {exc}")
            return 4
    label = ("FALSE-GREEN" if truth else "WRONG-ARM-FAILS-AS-EXPECTED") if args.wrong \
        else ("PASS" if truth else "FAIL")
    print(f"LIVE-PREVIEW {args.arm} {label} {detail}")
    return 0 if truth else 1


if __name__ == "__main__":
    raise SystemExit(main())
