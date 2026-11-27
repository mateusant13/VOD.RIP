"""Proofs for the continuous VOD-head refresher (acceptance items a, b, c).

Every proof runs in its own PROCESS so "restart" means exactly that, and every
proof that spends money uses an ISOLATED state file (`VODRIP_VOD_WARM_STATE`),
so a proof never disturbs the live pass that owns the real one.

    py -3 -m scripts.prove_warm_refresher skip      # (b) fresh head => 0 calls
    py -3 -m scripts.prove_warm_refresher resume1   # (c) first slice, then dies
    py -3 -m scripts.prove_warm_refresher resume2   # (c) a new process resumes
    py -3 -m scripts.prove_warm_refresher yield     # (a) the click outranks it
    py -3 -m scripts.prove_warm_refresher survive   # a warmed head SURVIVES 180 s
    py -3 -m scripts.prove_warm_refresher pool      # (a) the two token pools are DISJOINT
"""
from __future__ import annotations

import logging

log = logging.getLogger(__name__)
import json
import os
import sys
import tempfile
import threading
import time
import urllib.request
from pathlib import Path

BACKEND = Path(__file__).resolve().parent.parent / "backend"
REPO = BACKEND.parent
sys.path.insert(0, str(BACKEND))
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts" / "lib"))
from hidden_exec import no_window_kwargs  # noqa: E402
os.environ.setdefault("VODRIP_DATA_DIR", r"H:/VOD.RIP-data")

STATE = os.path.join(tempfile.gettempdir(), "vod_warm_refresher_proof_state.json")
TIMING = REPO / "state" / "preview-timing.jsonl"
API = "http://127.0.0.1:7897"


def _isolated() -> None:
    """Point the module at a scratch state file (proofs must not touch the live pass)."""
    os.environ["VODRIP_VOD_WARM_STATE"] = STATE


def _saved_channels() -> list:
    from deps import settings_mgr

    return list(getattr(settings_mgr.get(), "saved_channels", None) or [])


def _plan_rows():
    from services.preview import warm_refresher as wr

    return wr.build_plan(_saved_channels())["rows"]


def _as_channels(rows) -> list:
    """One synthetic channel carrying exactly these rows."""
    return [{
        "id": "proof", "displayName": "proof",
        "vodVideos": [
            {
                "platform": r["platform"], "url": r["url"], "title": r["title"],
                "duration": r["duration"], "created_at": r["created_at"],
                "content_kind": "vod",
            }
            for r in rows
        ],
    }]


def _spy_calls():
    """Count every outbound call the pass could make, at its own seams."""
    from services.preview import warm_refresher as wr
    from services.preview import vod_head as vh
    import services.kick_api_service as kick
    import services.twitch_gql_service as gql

    counts = {"capture": 0, "kick_resolve": 0, "twitch_resolve": 0, "head_warm": 0}
    real_capture, real_gql = wr._capture, gql.get_vod_playback_sync
    real_kick, real_vh = kick.resolve_kick_stream_api, vh.warm_vod_head_blocking

    wr._capture = lambda row: (counts.__setitem__("capture", counts["capture"] + 1),
                               real_capture(row))[1]
    gql.get_vod_playback_sync = lambda *a, **kw: (
        counts.__setitem__("twitch_resolve", counts["twitch_resolve"] + 1), real_gql(*a, **kw))[1]
    kick.resolve_kick_stream_api = lambda *a, **kw: (
        counts.__setitem__("kick_resolve", counts["kick_resolve"] + 1), real_kick(*a, **kw))[1]
    vh.warm_vod_head_blocking = lambda *a, **kw: (
        counts.__setitem__("head_warm", counts["head_warm"] + 1), real_vh(*a, **kw))[1]
    return wr, counts


def _ledger() -> Path:
    from services.preview._state import preview_root

    return preview_root() / "vod-warm-refresh.jsonl"


def _ledger_lines() -> list[dict]:
    try:
        return [json.loads(l) for l in _ledger().read_text(encoding="utf-8").splitlines() if l]
    except Exception:
        return []


# --- (b) a fresh head is skipped with ZERO network calls ---------------------

def phase_skip() -> int:
    _isolated()
    from services.preview import warm_refresher as wr

    rows = [r for r in _plan_rows() if r["platform"] == "Twitch"]
    fresh = [r for r in rows if wr.head_is_fresh("Twitch", r["vid"])[0]][:4]
    if len(fresh) < 2:
        print("SKIP-PROOF NOT POSSIBLE: fewer than 2 fresh Twitch rows right now")
        return 2
    mv, counts = _spy_calls()
    stats = mv.run_pass(
        saved_channels=_as_channels(fresh), budget_s=60, resolve_phase=False
    )
    print(json.dumps({
        "rows": len(fresh), "vids": [r["vid"] for r in fresh],
        "fresh_skipped": stats["fresh_skipped"],
        "network_calls(head)": stats["network_calls"],
        "resolve_calls(phase2)": stats["resolve_calls"],
        "captured": stats["captured"], "spy": counts,
    }, indent=1))
    ok = (
        stats["fresh_skipped"] == len(fresh)
        and stats["network_calls"] == 0
        and stats["resolve_calls"] == 0
        and counts["capture"] == 0
        and counts["twitch_resolve"] == 0
        and counts["kick_resolve"] == 0
        and counts["head_warm"] == 0
    )
    print("VERDICT", "ZERO-NETWORK-SKIP-CONFIRMED" if ok else "REFUTED")
    return 0 if ok else 1


# --- (c) a restart resumes instead of re-sweeping ---------------------------

def phase_resume1() -> int:
    """First slice of a 6-row pass, stopped after 3 rows, then the process dies.

    The rows are the FRESHEST ones on disk ON PURPOSE: a fresh row costs a stat
    and no request, so this proof isolates the RESUME semantics (does the next
    process continue, or start over?) from network luck. The `done_skipped`
    count in phase 2 is the witness: those rows are not even re-statted.
    """
    _isolated()
    from services.preview import warm_refresher as wr

    for suffix in ("", ".rows"):
        try:
            os.unlink(STATE + suffix)
        except OSError:
            pass
    fresh = [r for r in _plan_rows() if wr.head_is_fresh(r["platform"], r["vid"])[0]][:6]
    if len(fresh) < 6:
        print("RESUME-PROOF NOT POSSIBLE: fewer than 6 fresh rows right now")
        return 2
    channels = _as_channels(fresh)
    Path(STATE + ".rows").write_text(json.dumps(channels), encoding="utf-8")
    stats = wr.run_pass(
        saved_channels=channels, budget_s=60, resolve_phase=False, max_rows=3
    )
    state = wr.load_state()
    print(json.dumps({
        "phase": 1, "plan": stats["plan"], "cursor": stats["cursor"],
        "fresh_skipped": stats["fresh_skipped"],
        "captured": stats["captured"], "network_calls": stats["network_calls"],
        "done_on_disk": len(state.get("done") or []),
        "done_keys": sorted(state.get("done") or []),
        "pass_complete": stats["pass_complete"],
    }, indent=1))
    if not state.get("done") or stats["pass_complete"]:
        print("RESUME-PROOF NOT POSSIBLE: the first slice did not stop mid-pass")
        return 2
    # Kill point: this process exits here, mid-pass, with the state on disk.
    return 0


def phase_resume2() -> int:
    _isolated()
    from services.preview import warm_refresher as wr

    if not Path(STATE + ".rows").exists():
        print("no phase-1 state; run resume1 first")
        return 2
    channels = json.loads(Path(STATE + ".rows").read_text(encoding="utf-8"))
    done_before = list(wr.load_state().get("done") or [])
    mv, counts = _spy_calls()
    stats = mv.run_pass(saved_channels=channels, budget_s=60, resolve_phase=False)
    done_after = list(wr.load_state().get("done") or [])
    print(json.dumps({
        "phase": 2, "resumed_from": stats["resumed_from"],
        "done_before_restart": len(done_before),
        "done_skipped_this_pass": stats["done_skipped"],
        "fresh_skipped_this_pass": stats["fresh_skipped"],
        "captured_this_pass": stats["captured"],
        "dead_skipped_this_pass": stats["dead_skipped"],
        "cursor": stats["cursor"], "plan": stats["plan"],
        "network_calls": stats["network_calls"], "spy": counts,
    }, indent=1))
    ok = (
        stats["resumed_from"] == len(done_before) >= 1
        and stats["done_skipped"] == len(done_before)
        and stats["captured"] == 0
        and stats["network_calls"] == 0
        and stats["done_skipped"] + stats["fresh_skipped"]
        + stats["captured"] + stats["dead_skipped"] == stats["plan"]
    )
    print("VERDICT", "RESUMED-NOT-RESWEPT" if ok else "REFUTED")
    return 0 if ok else 1


# --- (a) a user's open is not delayed by a warm pass ------------------------

def _post_session(url: str) -> dict:
    body = json.dumps({
        "url": url, "crop_start": 0.0, "crop_end": 0.0, "prefer_height": 720,
    }).encode()
    req = urllib.request.Request(
        API + "/api/preview/session", data=body,
        headers={"content-type": "application/json"}, method="POST")
    t0 = time.monotonic()
    with urllib.request.urlopen(req, timeout=180) as resp:
        payload = json.loads(resp.read())
    payload["post_ms"] = int((time.monotonic() - t0) * 1000)
    return payload


def _session_timing(sid: str, timeout_s: float = 90.0) -> list[dict]:
    """Timing rows for one sid, waiting for `session_resolved` to land."""
    deadline = time.monotonic() + timeout_s
    seen: list[dict] = []
    while time.monotonic() < deadline:
        seen = []
        try:
            for line in TIMING.read_text(encoding="utf-8", errors="replace").splitlines():
                try:
                    rec = json.loads(line)
                except Exception as _swallowed:
                    log.debug("unparsable timing row: %s", _swallowed)
                    continue
                if str(rec.get("sid", "")).startswith(sid[:8]):
                    seen.append(rec)
        except OSError:
            pass
        if any(r.get("event") == "session_resolved" for r in seen):
            return seen
        time.sleep(1)
    return seen


def phase_yield() -> int:
    """Open a preview for the EXACT row a warm pass is asleep on.

    The pass runs in THIS process over Kick rows (the expensive path: at this
    box's learned floor one AUTO token is 21.4 s). Once its ledger shows the
    pool dry, the next row starts a 21.4 s governor wait — and a preview open of
    that same row is posted to the live API. The evidence is the pair: the
    pass's `wait_s` for the row vs the user's own `session_created` /
    `session_resolved` rows.
    """
    _isolated()
    from services.preview import warm_refresher as wr

    pending = [r for r in _plan_rows()
               if r["platform"] == "Kick" and not wr.head_is_fresh("Kick", r["vid"])[0]]
    if len(pending) < 3:
        print("YIELD-PROOF NOT POSSIBLE: fewer than 3 cold Kick rows right now")
        return 2
    marker = len(_ledger_lines())
    result: dict = {}

    def _pass() -> None:
        result.update(wr.run_pass(
            saved_channels=_as_channels(pending[:4]), budget_s=180, resolve_phase=False))

    thread = threading.Thread(target=_pass, name="proof-warm-pass", daemon=True)
    thread.start()

    # Wait until the pass's own ledger shows it has started waiting for a row:
    # two captures drain a 2.8-token pool, so capture #2's tail is the 21.4 s wait
    # of capture #3.
    victim = None
    deadline = time.monotonic() + 240
    captures = 0
    while time.monotonic() < deadline and captures < 2:
        lines = _ledger_lines()[marker:]
        mine = [l for l in lines if l.get("event") == "capture"
                and l.get("vid") in {r["vid"] for r in pending[:4]}]
        if len(mine) > captures:
            captures = len(mine)
            victim = pending[min(captures, len(pending) - 1)]
        time.sleep(1)
    if victim is None:
        print("YIELD-PROOF NOT POSSIBLE: the warm pass never reached its second capture")
        return 2

    session = _post_session(victim["url"])
    sid = session.get("session_id", "")  # fail-fast-ok: session.get() is an in-process mapping/queue access, not an HTTP request
    print(json.dumps({
        "victim": {"platform": "Kick", "vid": victim["vid"], "channel": victim["channel"],
                   "url": victim["url"]},
        "user_post": {"sid": sid, "post_ms": session.get("post_ms"),  # fail-fast-ok: session.get() is an in-process mapping/queue access, not an HTTP request
                      "resolving": session.get("resolving")},  # fail-fast-ok: session.get() is an in-process mapping/queue access, not an HTTP request
    }, indent=1))
    timing = _session_timing(sid)
    for rec in timing:
        print("TIMING", json.dumps({k: rec.get(k) for k in
              ("ts", "event", "platform", "sid", "server_ms", "detail")}))
    created = next((r for r in timing if r.get("event") == "session_created"), {})
    resolved = next((r for r in timing if r.get("event") == "session_resolved"), {})
    # The pass's own line for the SAME row: what the click would have paid.
    warm_wait = None
    for _ in range(60):
        for line in _ledger_lines()[marker:]:
            if line.get("vid") == victim["vid"] and line.get("event") == "capture":
                warm_wait = line
                break
        if warm_wait:
            break
        time.sleep(1)
    print("WARM_PASS_ROW", json.dumps(warm_wait))
    head_hit = [r for r in timing if r.get("event") == "segment_serve"
                and "vod_head" in str(r.get("detail") or "")]
    ok = (
        int(session.get("post_ms") or 10 ** 6) < 5000  # fail-fast-ok: session.get() is an in-process mapping/queue access, not an HTTP request
        and int(created.get("server_ms") or 10 ** 6) < 3000
        and int(resolved.get("server_ms") or 10 ** 6) < 10000
    )
    print(json.dumps({
        "user_session_created_ms": created.get("server_ms"),
        "user_session_resolved_ms": resolved.get("server_ms"),
        "warm_wait_before_same_row_s": (warm_wait or {}).get("wait_s"),
        "head_serve_rows": len(head_hit),
    }, indent=1))
    print("VERDICT", "USER-NOT-QUEUED-BEHIND-WARM" if ok else "REFUTED")
    return 0 if ok else 1


def phase_survive() -> int:
    """A head that was warmed is still there, byte-identical, at +60 s and +180 s.

    Demand from the client lane: the head dir dropped 638 -> 266 files in 2 min
    while no byte budget was near its cap, so "warmed" can silently go cold.
    Uses TWITCH only (cheap, ungoverned) so the proof cannot eat a Kick token.
    """
    _isolated()
    from services.preview import warm_refresher as wr
    from services.preview import vod_head as vh

    # A few rows, NOT one: the first Twitch row of a plan is often a dead VOD,
    # and this arm must not fail on the plan's luck.
    stats = wr.run_pass(
        saved_channels=_saved_channels(), resolve_phase=False,
        budget_s=45, max_rows=300,
    )
    if not stats.get("captured"):
        print(json.dumps({"error": "no head landed in this slice", "stats": stats}))
        return 2
    # The row to watch is the one THIS pass just wrote: newest .bin on disk.
    newest = max(
        vh._vod_head_dir().glob("twitch_*.bin"), key=lambda p: p.stat().st_mtime
    )
    age = time.time() - newest.stat().st_mtime
    if age > 240:
        print(json.dumps({"error": "newest twitch head is not from this pass",
                          "age_s": round(age, 1), "stats": stats}))
        return 2
    vid = newest.stem.rsplit("_", 1)[0].split("_", 1)[1]
    meta = vh._best_vod_head("Twitch", vid)
    if not meta:
        print(json.dumps({"error": "warm reported captured but no meta", "vid": vid,
                          "stats": stats}))
        return 2

    def snap():
        bin_path = Path(meta["path"])
        pl = sorted(Path(meta["path"]).parent.glob(f"twitch_{vid}_pl_*.m3u8"))
        import hashlib
        b = bin_path.read_bytes() if bin_path.is_file() else b""
        return {
            "exists": bin_path.is_file(),
            "bytes": len(b),
            "mtime": bin_path.stat().st_mtime if bin_path.is_file() else None,
            "sha256_16": hashlib.sha256(b).hexdigest()[:16],
            "playlists": [p.name for p in pl],
            "total_files": len(list(bin_path.parent.iterdir())),
        }

    t0 = snap()
    time.sleep(60)
    t60 = snap()
    time.sleep(120)
    t180 = snap()
    ok = all(
        s["exists"] and s["bytes"] == t0["bytes"] and s["sha256_16"] == t0["sha256_16"]
        and s["mtime"] == t0["mtime"]
        for s in (t60, t180)
    )
    print(json.dumps({
        "vid": vid,
        "head_path": meta["path"],
        "t0": t0,
        "t60": t60,
        "t180": t180,
        "captured_by": stats["captured"],
    }, indent=1))
    print("VERDICT", "HEAD-SURVIVES-180S" if ok else "HEAD-VANISHED-OR-CHANGED")
    return 0 if ok else 1


def phase_pool() -> int:
    """(a) measured WITHOUT the network: a background capture can only ever wait
    on the AUTO pool, so a user open cannot queue behind it.

    `rate_budget.acquire` keeps `auto_tokens` and `user_tokens` per platform
    (rate_budget.py:639-652). Drain the auto pool until it refuses, then ask for
    a USER token: the user's wait must be 0 ms while the background's is ~21 s.
    """
    from services import rate_budget as rb

    auto = []
    for i in range(6):
        d = rb.acquire("kick", "auto")
        auto.append({"allowed": d.allowed, "wait_s": round(d.wait_s, 1),
                     "tokens": round(d.tokens, 2)})
        if not d.allowed:
            break
    t0 = time.perf_counter()
    user = rb.acquire("kick", "user")
    user_ms = (time.perf_counter() - t0) * 1000.0
    bg = next((a for a in auto if not a["allowed"]), None)
    ok = user.allowed and user.wait_s == 0.0 and bg is not None
    print(json.dumps({
        "auto_draws": auto,
        "auto_refused_wait_s": bg and bg["wait_s"],
        "user_allowed": user.allowed,
        "user_wait_s": user.wait_s,
        "user_acquire_ms": round(user_ms, 3),
        "user_pool_tokens": round(user.tokens, 2),
    }, indent=1))
    print("VERDICT", "USER-POOL-INDEPENDENT-OF-AUTO" if ok else "REFUTED")
    return 0 if ok else 1


# --- (d) a FROZEN GATE is the platform's answer, not the row's ---------------

def phase_gate() -> int:
    """A gate refusal must NOT mark rows dead, and must stop touching that platform.

    Measured defect (2026-11-08, live ledger `vod-warm-refresh.jsonl`): 63 Kick
    failures vs 12 successes, EIGHT of them `KickGateError` in the SAME second,
    every one written to `dead` with a one-hour cooldown and never retried until
    it expired -- Kick warm coverage sat at 2/33 (6 %) while the heads on disk
    aged past the 6 h floor. A shut gate is the platform saying "not now"; the
    rows must stay retryable and the pass must skip the rest of that platform.
    """
    _isolated()
    # The scratch state must start EMPTY: a `dead` entry written by an earlier
    # arm carries a one-hour cooldown, and the next arm would then read that
    # arm's burial as its own result (measured: the RED arm's 2 dead rows made
    # the restored GREEN arm report dead_kick_after=2 and FAIL).
    try:
        Path(STATE).unlink()
    except FileNotFoundError:
        pass
    from services.preview import warm_refresher as wr

    # SYNTHETIC rows, not plan rows: `_capture` is patched below, so nothing is
    # fetched, and the arm must not depend on which live heads happen to be
    # stale (measured: once a real Kick pass warmed them, the arm skipped all
    # four as fresh and reported gate_closed_skipped=0 -- a proof that passes or
    # fails with the weather). These vids have no head on disk by construction.
    kick = [{
        "platform": "Kick",
        "vid": f"00000000-0000-4000-8000-00000000000{n}",
        "url": f"https://kick.com/proof/videos/00000000-0000-4000-8000-00000000000{n}",
        "key": f"kick_00000000-0000-4000-8000-00000000000{n}",
        # Distinct title, duration and date per row: `same_warm_stream` collapses
        # rows that look like one broadcast, and four identical fakes deduped to
        # ONE row (measured: gate_closed_skipped=1 instead of 4).
        "channel": "proof", "title": f"gate proof {n}",
        "duration": 60 + n, "created_at": f"2026-01-0{n}T00:00:00Z",
    } for n in range(1, 5)]
    if len(kick) < 3:
        print("GATE-PROOF NOT POSSIBLE: fewer than 3 Kick rows in the plan")
        return 2
    real_capture = wr._capture
    wr._capture = lambda row: {"ok": False, "error": "KickGateError", "ms": 0}
    try:
        stats = wr.run_pass(
            saved_channels=_as_channels(kick), budget_s=60, resolve_phase=False
        )
    finally:
        wr._capture = real_capture
    state = wr.load_state()
    dead = state.get("dead") or {}
    dead_kick = [k for k in dead if k.startswith("kick_")]
    print(json.dumps({
        "rows": len(kick),
        "gate_closed_skipped": stats.get("gate_closed_skipped"),
        "failed": stats.get("failed"),
        "captured": stats.get("captured"),
        "dead_kick_after": len(dead_kick),
    }, indent=1))
    ok = (
        stats.get("gate_closed_skipped", 0) >= 1          # the refusal was counted
        and stats.get("failed", 1) == 0                    # … and not as a row failure
        and stats.get("captured", 1) == 0
        and not dead_kick                                  # … and no row was buried
    )
    print("GATE-PROOF", "PASS" if ok else "FAIL")
    return 0 if ok else 1


def main() -> int:
    phase = (sys.argv[1] if len(sys.argv) > 1 else "skip").strip()
    return {
        "skip": phase_skip,
        "resume1": phase_resume1,
        "resume2": phase_resume2,
        "yield": phase_yield,
        "survive": phase_survive,
        "pool": phase_pool,
        "gate": phase_gate,
    }.get(phase, lambda: print("unknown phase") or 2)()


if __name__ == "__main__":
    sys.exit(main())
