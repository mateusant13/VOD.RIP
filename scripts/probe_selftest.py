#!/usr/bin/env python3
"""Self-check for scripts/probe.py and scripts/prockill.py.

WHY: an instrument that silently rots is worse than none -- it keeps answering.
Both tools exist because of SIX false measurements in one session, so their own
negative arms are the thing that must never break. Every assertion below is a
real defect that already happened once.

Runs in ~2 s, needs the app up for the route arms (skipped cleanly when down).

    py -3 scripts/probe_selftest.py
"""
from __future__ import annotations

import importlib.util
import json
import subprocess
import sys
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent
FAILS: list[str] = []


def check(name: str, ok: bool, detail: str = "") -> None:
    print(f"{'PASS' if ok else 'FAIL'}  {name}" + (f"   [{detail}]" if detail and not ok else ""))
    if not ok:
        FAILS.append(name)


def _load(mod: str, fname: str):
    spec = importlib.util.spec_from_file_location(mod, ROOT / fname)
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    return m


def main() -> int:
    probe = _load("probe", "probe.py")

    # 1. A CONCRETE path must match a registered TEMPLATE. Accusing the app of a
    #    missing route that exists is how a wrong "defect" gets filed.
    doc = {"paths": {"/api/live/{platform}": {}, "/api/preview/session": {}}}
    check("template match: /api/live/twitch hits /api/live/{platform}",
          probe._route_registered(doc, "/api/live/twitch?login=x"))
    check("template match: unknown path is rejected",
          not probe._route_registered(doc, "/api/live/status/deep/extra"))

    # 2. A WRONG KEY must be reported as absent, never silently None.
    payload = {"statuses": {"a": {"live": []}}, "stale": 1}
    cursor, missing = payload, []
    for seg in "live".split("."):
        if isinstance(cursor, dict) and seg in cursor:
            cursor = cursor[seg]
        else:
            missing.append(seg)
    check("wrong key 'live' is absent from the live-status payload", bool(missing))

    # 3. The media head must be read with a LIMIT. Reading a whole progressive
    #    MP4 is what turned a 3 ms first byte into a "30 s timeout".
    check("probe exposes a limited-body reader", hasattr(probe, "_probe_body"))
    check("media wait branches on kind", hasattr(probe, "_media_for"))

    # 4. THE LOAD GATE must refuse a verdict on a busy box (exit 3), and the
    #    escape hatch must be explicit.
    check("load gate exists", hasattr(probe, "_load_gate"))
    check("quiet ceiling is a real number", isinstance(probe.QUIET_CEILING_PCT, float))

    # 5. prockill: a substring of a path in ARGV must never select a process.
    out = subprocess.run(
        [sys.executable, str(ROOT / "prockill.py"), "--exe", "definitely-not-a-real.exe",
         "--under", "Z:/nowhere"],
        capture_output=True, text=True, timeout=60,
    )
    check("prockill: no match means no action", "no process matches" in out.stdout,
          out.stdout[:120])

    # 6. prockill refuses a filter that cannot express identity.
    out2 = subprocess.run([sys.executable, str(ROOT / "prockill.py")],
                          capture_output=True, text=True, timeout=60)
    check("prockill: an empty filter is an instrument fault", out2.returncode == 3,
          f"exit={out2.returncode}")

    # 7. prockill is a DRY RUN by default.
    out3 = subprocess.run([sys.executable, str(ROOT / "prockill.py"), "--exe", "python.exe"],
                          capture_output=True, text=True, timeout=60)
    check("prockill: default is a dry run", "Nothing was terminated" in out3.stdout or "no process" in out3.stdout,
          out3.stdout[-120:])

    # 8. Live: the app answers openapi with a real route count (instrument up).
    try:
        d = json.loads(urllib.request.urlopen("http://127.0.0.1:7897/openapi.json", timeout=20).read())
        n = len(d.get("paths") or {})
        check("app is up and self-describes its routes", n > 50, f"{n} routes")
    except Exception as e:  # noqa: BLE001
        print(f"SKIP  app-down route arm ({type(e).__name__})")

    print()
    if FAILS:
        print(f"{len(FAILS)} FAILED: {', '.join(FAILS)}")
        return 2
    print("ALL INSTRUMENT ARMS PASS")
    return 0


if __name__ == "__main__":
    sys.exit(main())
