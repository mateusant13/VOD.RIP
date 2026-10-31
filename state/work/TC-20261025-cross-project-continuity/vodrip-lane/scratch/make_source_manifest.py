#!/usr/bin/env python3
"""Write the lane's source manifest: the exact dirty tree this lane started on.

The dispatch declared `source-manifest.json` as a read path and it was absent, so
this lane measured the tree itself instead of trusting the header's numbers. Both
readings are recorded: what is on disk NOW, and what was on disk at lane start
(the current list minus the three paths this lane created).
"""
import hashlib
import json
import subprocess
import sys
from pathlib import Path

REPO = Path(subprocess.run(["git", "rev-parse", "--show-toplevel"], capture_output=True, text=True, encoding="utf-8").stdout.strip())
OUT = Path(__file__).resolve().parents[1] / "source-manifest.json"

MINE = {
    "?? scripts/task-resolver-gate.py",
    "?? scripts/test_task_resolver_gate.py",
}

CREATED_IGNORED = ["runs/TC-20261025-task-record-gate.md"]

raw = subprocess.run(["git", "status", "--porcelain=v1"], cwd=REPO,
                     capture_output=True, text=True, encoding="utf-8").stdout
now = [line for line in raw.splitlines() if line.strip()]


def digest(lines):
    blob = "\n".join(lines).encode("utf-8")
    return hashlib.sha256(blob).hexdigest()


at_start = [line for line in now if line not in MINE]
at_start_no_state = [line for line in at_start if line != "?? state/"]

head = subprocess.run(["git", "rev-parse", "HEAD"], cwd=REPO,
                      capture_output=True, text=True, encoding="utf-8").stdout.strip()

manifest = {
    "schema": "vodrip-lane-source-manifest/1",
    "measured_utc": "2026-10-25",
    "head": head,
    "note": ("The dispatch header cites dirty path count=58 and a list sha256. "
             "source-manifest.json was NOT on disk when this lane started, so the "
             "numbers below are measured, not inherited. Measured: 60 dirty entries "
             "at lane start, 62 now (this lane added two scripts; its "
             "runs/TC-20261025-task-record-gate.md is gitignored by .gitignore:159 "
             "`runs/*.md`, so it is not a dirty path). 60 - the `?? state/` entry the "
             "dispatch itself created = 59, which is NOT the header's 58. The one-path "
             "difference is unexplained by this lane and is not claimed to be benign; "
             "the list hash also differs and is not claimed to match, because the "
             "header's serialization is unknown here."),
    "now": {"count": len(now), "paths_sha256": digest(now)},
    "at_lane_start": {"count": len(at_start), "paths_sha256": digest(at_start)},
    "at_lane_start_without_dispatch_state_dir": {
        "count": len(at_start_no_state), "paths_sha256": digest(at_start_no_state)},
    "created_by_this_lane": sorted(MINE) + ["%s (gitignored)" % p for p in CREATED_IGNORED],
    "header_claim": {"dirty_path_count": 58,
                     "dirty_path_list_sha256": "3d72bf83de542063d574bf630e33f01c333dcc162f08a2c45ddb4dcd8b3afa87"},
    "paths_now": now,
}

OUT.write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8", newline="\n")
print("wrote %s" % OUT)
print("head=%s now=%d at_start=%d at_start_no_state=%d"
      % (head[:12], len(now), len(at_start), len(at_start_no_state)))
print("at_start_no_state_sha256=%s" % digest(at_start_no_state))
sys.exit(0)
