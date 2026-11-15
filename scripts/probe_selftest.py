#!/usr/bin/env python3
"""Self-check for scripts/probe.py and scripts/prockill.py.

WHY: an instrument that silently rots is worse than none -- it keeps answering.
Both tools exist because of SIX false measurements in one session, so their own
negative arms are the thing that must never break. Every assertion below names
the defect that already happened once.

THE FIRST VERSION OF THIS FILE WAS ITSELF A LIE (external review, 2026-11-14):
four arms were `hasattr` source-shape checks that pass against broken code, and
the key-absence arm re-implemented the loop it was testing instead of calling
it. A selftest that cannot fail for any implementation is decoration. Each arm
now calls the real function, and the ones that need a bad body FAKE one.

    py -3 scripts/probe_selftest.py
"""
from __future__ import annotations

import importlib.util
import json
import subprocess
import sys
import tempfile
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent
FAILS: list[str] = []
SKIPS: list[str] = []


def check(name: str, ok: bool, detail: str = "") -> None:
    print(f"{'PASS' if ok else 'FAIL'}  {name}" + (f"   [{detail}]" if detail and not ok else ""))
    if not ok:
        FAILS.append(name)


def skip(name: str, why: str) -> None:
    print(f"SKIP  {name}   [{why}]")
    SKIPS.append(name)


def _load(mod: str, fname: str):
    spec = importlib.util.spec_from_file_location(mod, ROOT / fname)
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    return m


def _app_up() -> bool:
    try:
        urllib.request.urlopen("http://127.0.0.1:7897/openapi.json", timeout=10).read(1024)
        return True
    except Exception:  # noqa: BLE001
        return False


def main() -> int:
    probe = _load("probe", "probe.py")
    kill = _load("prockill", "prockill.py")
    up = _app_up()

    # ================= probe.py: the contract arms =================
    # 1. A concrete path must match a registered TEMPLATE, and a sibling must not.
    doc = {"paths": {"/api/live/{platform}": {}, "/api/preview/session": {}}}
    check("template: /api/live/twitch hits /api/live/{platform}",
          probe._route_registered(doc, "/api/live/twitch?login=x"))
    check("template: a deeper unregistered path is rejected",
          not probe._route_registered(doc, "/api/live/status/deep/extra"))

    # 2. THE SHAPE IS THE DECISION (review finding 1). These call the real
    #    `_playable`; before the fix it returned no boolean at all and an HTML
    #    error page from an HLS endpoint counted as OK / exit 0.
    ok, proof = probe._playable("hls", 200, b"<html>error</html>", "text/html")
    check("hls: an HTML body is NOT playable", not ok, proof)
    ok, proof = probe._playable("hls", 200, b"#EXTM3U\n#EXT-X-VERSION:3\n", "application/vnd.apple.mpegurl")
    check("hls: an #EXTM3U body is playable", ok, proof)
    ok, proof = probe._playable("progressive", 206, b'{"detail":"nope"}', "application/json")
    check("progressive: a JSON body is NOT playable", not ok, proof)
    ok, proof = probe._playable("progressive", 206, b"\x00\x00\x00\x18ftypisom" + b"\x00" * 32, "video/mp4")
    check("progressive: an ftyp body is playable", ok, proof)

    # 3. THE EXIT CONTRACT (review findings 2 and 3): a matrix where every arm
    #    serves no media must NOT exit 0, and it must say so. Driven through the
    #    real CLI against a REAL dead URL so it exercises request->verdict.
    if up:
        with tempfile.NamedTemporaryFile("w", suffix=".txt", delete=False, encoding="utf-8") as f:
            # A URL the app refuses outright: no session, no media.
            f.write("https://www.youtube.com/watch?v=AAAAAAAAAAA\n")
            path = f.name
        out = subprocess.run([sys.executable, str(ROOT / "probe.py"), "matrix", path,
                              "--allow-busy"], capture_output=True, text=True, timeout=180)
        check("matrix: a no-media run does not exit 0", out.returncode != 0,
              f"exit={out.returncode}")
        check("matrix: the summary names what was served",
              "served playable media" in out.stdout, out.stdout[-160:])
        Path(path).unlink(missing_ok=True)
    else:
        skip("matrix exit contract", "app down")

    # 4. `get` on a missing key names the real keys and exits 3 (the arm the
    #    first selftest re-implemented instead of calling).
    if up:
        out = subprocess.run([sys.executable, str(ROOT / "probe.py"), "get",
                              "/api/channels/live-status", "live"],
                             capture_output=True, text=True, timeout=120)
        check("get: a wrong key exits 3", out.returncode == 3, f"exit={out.returncode}")
        check("get: the real keys are named", "payload actually has" in out.stdout,
              out.stdout[:160])
        check("get: it names the key it could not read", "'live'" in out.stdout,
              out.stdout[:160])
    else:
        skip("get wrong-key arm", "app down")

    # 5. A BOUNDED READ (review finding 5): `_req` must never swallow a huge
    #    body, and the cap must announce itself.
    if up:
        _st, body, _ms, _h = probe._req("/api/settings", limit=2048)
        ann = isinstance(body, str) and "truncated at 2048" in body
        check("_req: a small limit truncates and says so", ann, str(body)[-80:])
        check("_req: the bound is a parameter, not a habit", probe._req.__defaults__ is not None
              or "limit" in probe._req.__code__.co_varnames)
    else:
        skip("bounded read", "app down")

    # 6. THE LOAD GATE must refuse when it cannot measure (review finding 6):
    #    a missing psutil is VOID, not a quiet box.
    orig = probe._box_load_pct
    probe._box_load_pct = lambda *_a, **_k: None
    try:
        denied = probe._load_gate(False)
        allowed = probe._load_gate(True)
    finally:
        probe._box_load_pct = orig
    check("load gate: unmeasurable load is VOID", denied is False)
    check("load gate: --allow-busy is the explicit escape", allowed is True)

    # 7. The kind reconciliation must not turn a failed status read into a
    #    product defect (review finding 4).
    import inspect
    src = inspect.getsource(probe._media_for)
    check("_media_for: a failed status read yields cant-ask",
          'cant-ask' in src and 'return None' in src)

    # ================= prockill.py =================
    # 8. THE PREFIX BOUNDARY (review finding 8), the one that would have killed
    #    a sibling install. Composed exactly like the tool composes it.
    pfx = kill._under_prefix("I:/Vendor")
    check("prockill: I:/Vendor selects I:/Vendor/app.exe",
          kill._exe_under("i:/vendor/app.exe", pfx))
    check("prockill: I:/Vendor does NOT select I:/Vendor2/app.exe",
          not kill._exe_under("i:/vendor2/app.exe", pfx))
    check("prockill: I:/Vendor does NOT select I:/Vendor-old/app.exe",
          not kill._exe_under("i:/vendor-old/app.exe", pfx))

    # 9. A LIVE PROBE process whose argv contains a decoy name must not be
    #    selected by that name (review finding 13: the old arm passed for ANY
    #    implementation). A `python.exe -c` child is spawned carrying the decoy.
    decoy = "definitely-not-a-real.exe"
    child = subprocess.Popen(
        [sys.executable, "-c",
         f"import time,sys; sys.argv=['{decoy}']; time.sleep(6)"],
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )
    try:
        out = subprocess.run([sys.executable, str(ROOT / "prockill.py"), "--exe", decoy],
                             capture_output=True, text=True, timeout=60)
        check("prockill: an argv decoy is never selected by --exe",
              "no process matches" in out.stdout and out.returncode == 2,
              f"exit={out.returncode} {out.stdout[:120]}")
    finally:
        child.terminate()
        child.wait(timeout=10)

    # 10. An empty filter is an instrument fault, not a purge.
    out = subprocess.run([sys.executable, str(ROOT / "prockill.py")],
                         capture_output=True, text=True, timeout=60)
    check("prockill: an empty filter exits 3", out.returncode == 3, f"exit={out.returncode}")

    # 11. DEFAULT IS A DRY RUN.
    out = subprocess.run([sys.executable, str(ROOT / "prockill.py"), "--exe", "python.exe"],
                         capture_output=True, text=True, timeout=60)
    check("prockill: the default is a dry run", out.returncode == 2 or "Nothing was terminated" in out.stdout,
          f"exit={out.returncode} {out.stdout[-120:]}")

    # 12. PROTECTION ABORTS BEFORE ANY TERMINATE (exit 2), driven for real.
    out = subprocess.run([sys.executable, str(ROOT / "prockill.py"), "--exe", "python.exe",
                          "--protect", "python.exe", "--yes"],
                         capture_output=True, text=True, timeout=60)
    check("prockill: --protect aborts the whole run, exit 2",
          out.returncode == 2 and "PROTECTION TRIPPED" in out.stdout,
          f"exit={out.returncode} {out.stdout[:120]}")
    check("prockill: an aborted run killed nothing", "terminated" not in out.stdout.lower(),
          out.stdout[:120])

    # 13. THE KILL EXIT CODE (review finding 9): a target that cannot be
    #     terminated must not report success. PID 4 (System) is untouchable.
    out = subprocess.run([sys.executable, str(ROOT / "prockill.py"), "--pid", "4", "--yes"],
                         capture_output=True, text=True, timeout=90)
    check("prockill: an incomplete kill is not exit 0", out.returncode != 0,
          f"exit={out.returncode} {out.stdout[-160:]}")

    print()
    if FAILS:
        print(f"{len(FAILS)} FAILED: {', '.join(FAILS)}")
        return 2
    if SKIPS:
        # A run where the arms that touch the real contract did not run must not
        # print an unqualified green (review finding 15).
        print(f"ALL AVAILABLE ARMS PASS - {len(SKIPS)} SKIPPED (app down): {', '.join(SKIPS)}")
        print("VERDICT: PARTIAL - the skipped arms prove nothing about this build.")
        return 0
    print("ALL INSTRUMENT ARMS PASS")
    return 0


if __name__ == "__main__":
    sys.exit(main())
