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

import sys as _sys
from pathlib import Path as _Path
_sys.path.insert(0, str(_Path(__file__).resolve().parent / 'lib'))
from hidden_exec import no_window_kwargs  # noqa: E402

import importlib.util
import json
import os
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
                              "--allow-busy"], capture_output=True, text=True, timeout=180, **no_window_kwargs({}), )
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
                             capture_output=True, text=True, timeout=120, **no_window_kwargs({}), )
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
        # N6 (review): the fixture must be MEASURED, and measured with a limit
        # big enough to hold it. `/api/settings` is over 1 MiB on this box, so
        # reading it at the default cap truncated it and the arm could not even
        # see the size it was asserting about.
        _full_st, full, _fms, _fh = probe._req("/api/settings", limit=8 << 20)
        if not isinstance(full, dict):
            skip("bounded read", f"settings unreadable at 8 MiB ({str(full)[:60]})")
        else:
            size = len(json.dumps(full))
            _st, body, _ms, _h = probe._req("/api/settings", limit=2048)
            check("_req: a small limit truncates and says so",
                  probe._is_truncated(body) and size > 2048, f"size={size} {str(body)[:60]}")
            _st2, body2, _ms2, _h2 = probe._req("/api/settings", limit=8 << 20)
            check("_req: a big enough limit parses the whole payload",
                  isinstance(body2, dict), str(body2)[:60])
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
    #    product defect (review finding 4). BEHAVIOURAL: the old arm grepped
    #    the source for the literals 'cant-ask'/'return None', which passes for
    #    any implementation that contains them.
    real_probe_body, real_req = probe._probe_body, probe._req
    try:
        # (a) the media GET answers 409 -> the status read FAILS -> cant-ask
        probe._probe_body = lambda *_a, **_k: (409, b"", 1.0, "")
        probe._req = lambda *_a, **_k: (None, "ConnectionRefused: stub", 1.0, {})
        _ms, _pf, _k, outcome = probe._media_for("deadbeef", "hls", 1.0)
        check("_media_for: a failed status read yields cant-ask", outcome == "cant-ask", outcome)

        # (b) 409 and the session still says the same kind -> a real verdict
        probe._req = lambda *_a, **_k: (200, {"kind": "hls"}, 1.0, {})
        _ms, _pf, _k, outcome = probe._media_for("deadbeef", "hls", 1.0)
        check("_media_for: 409 with an unchanged kind is not-playable",
              outcome == "not-playable", outcome)

        # (c) 429 for the whole deadline is TRANSIENT, never a product verdict
        probe._probe_body = lambda *_a, **_k: (429, b"", 1.0, "")
        _ms, pf, _k, outcome = probe._media_for("deadbeef", "hls", 0.6)
        check("_media_for: a 429 deadline is cant-ask, not a product failure",
              outcome == "cant-ask", f"{outcome} / {pf}")
    finally:
        probe._probe_body, probe._req = real_probe_body, real_req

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
     **no_window_kwargs({}), )
    try:
        out = subprocess.run([sys.executable, str(ROOT / "prockill.py"), "--exe", decoy],
                             capture_output=True, text=True, timeout=60, **no_window_kwargs({}), )
        check("prockill: an argv decoy is never selected by --exe",
              "no process matches" in out.stdout and out.returncode == 2,
              f"exit={out.returncode} {out.stdout[:120]}")
    finally:
        child.terminate()
        child.wait(timeout=10)

    # 9b. N3: a path filter given WITH --pid must still be enforced. Our own
    #     python lives outside I:/NoSuchVendor, so the run must match nothing
    #     and say so rather than kill the pid it was handed.
    out = subprocess.run([sys.executable, str(ROOT / "prockill.py"),
                          "--pid", str(child.pid), "--under", "I:/NoSuchVendor"],
                         capture_output=True, text=True, timeout=60, **no_window_kwargs({}), )
    check("prockill: --pid does not discard --under",
          "no process matches" in out.stdout and out.returncode == 2,
          f"exit={out.returncode} {out.stdout[:120]}")

    # 10. An empty filter is an instrument fault, not a purge.
    out = subprocess.run([sys.executable, str(ROOT / "prockill.py")],
                         capture_output=True, text=True, timeout=60, **no_window_kwargs({}), )
    check("prockill: an empty filter exits 3", out.returncode == 3, f"exit={out.returncode}")

    # 11. DEFAULT IS A DRY RUN.
    out = subprocess.run([sys.executable, str(ROOT / "prockill.py"), "--exe", "python.exe"],
                         capture_output=True, text=True, timeout=60, **no_window_kwargs({}), )
    check("prockill: the default is a dry run", out.returncode == 2 or "Nothing was terminated" in out.stdout,
          f"exit={out.returncode} {out.stdout[-120:]}")

    # 12. PROTECTION ABORTS BEFORE ANY TERMINATE (exit 2), driven for real.
    # N5 (review): this used to protect `python.exe` and run `--yes`. It only
    # survives because protection trips -- a regression there would have
    # terminated EVERY python on the box, including the app and the agent
    # runner. A safety test must not hold the thing it tests by the throat:
    # it now spawns its own decoy and protects THAT.
    victim = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"],
                              stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, **no_window_kwargs({}), )
    exe_name = os.path.basename(sys.executable)  # Popen has no `.name`
    try:
        out = subprocess.run([sys.executable, str(ROOT / "prockill.py"),
                              "--pid", str(victim.pid), "--protect", exe_name,
                              "--yes"],
                             capture_output=True, text=True, timeout=60, **no_window_kwargs({}), )
        check("prockill: --protect aborts the whole run, exit 2",
              out.returncode == 2 and "PROTECTION TRIPPED" in out.stdout,
              f"exit={out.returncode} {out.stdout[:120]}")
        check("prockill: the protected process SURVIVED the aborted run",
              victim.poll() is None, "the decoy was terminated")
    finally:
        if victim.poll() is None:
            victim.terminate()
            victim.wait(timeout=10)

    # 13. THE KILL EXIT CODE (review finding 9): a target that cannot be
    #     terminated must not report success. PID 4 (System) is untouchable.
    out = subprocess.run([sys.executable, str(ROOT / "prockill.py"), "--pid", "4", "--yes"],
                         capture_output=True, text=True, timeout=90, **no_window_kwargs({}), )
    check("prockill: an incomplete kill is not exit 0", out.returncode != 0,
          f"exit={out.returncode} {out.stdout[-160:]}")

    print()
    if FAILS:
        print(f"{len(FAILS)} FAILED: {', '.join(FAILS)}")
        return 2
    if SKIPS:
        # A run where the arms that touch the real contract did not run must not
        # print an unqualified green (review finding 15).
        print(f"ALL AVAILABLE ARMS PASS - {len(SKIPS)} SKIPPED: {', '.join(SKIPS)}")
        print("VERDICT: PARTIAL - the skipped arms prove nothing about this build.")
        # #15 (review): returning 0 here made a run where every contract arm was
        # skipped indistinguishable from a clean run to CI. PARTIAL is not green.
        return 3
    print("ALL INSTRUMENT ARMS PASS")
    return 0


if __name__ == "__main__":
    sys.exit(main())
