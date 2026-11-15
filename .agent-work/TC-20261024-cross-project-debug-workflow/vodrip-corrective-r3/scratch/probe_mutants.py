"""Measure what each mutant does, so the RED is attributed to the removed guard."""
import json
import subprocess
import sys
import tempfile
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_delta_minimize as T


def main():
    out = {}
    with tempfile.TemporaryDirectory() as d:
        root = Path(d)
        # --- tree guard removed -------------------------------------------------
        mutant = T._mutant(root / "tg", T.TREE_GUARD_ANCHOR, T.TREE_GUARD_MUTATION)
        rc, rep, _ = T._reduce(root / "tg", T.NOISE[:4] + ["BAD"] + T.NOISE[4:] + ["PAIR"],
                               "orphan", tool=mutant)
        marker = root / "tg" / "marker-orphan.txt"
        time.sleep(T.DESCENDANT_PROOF_WAIT_S)
        out["tree-guard-mutant"] = {
            "rc": rc, "verdict": (rep or {}).get("verdict"),
            "tree_guard": (rep or {}).get("tree_guard"),
            "marker_after_s": T.DESCENDANT_PROOF_WAIT_S,
            "marker_written": marker.exists(),
        }

        # --- output latch removed ----------------------------------------------
        mutant2 = T._mutant(root / "lk", T.OUTPUT_LOCK_ANCHOR, T.OUTPUT_LOCK_MUTATION)
        rc1, out1, err1, rc2, out2, err2, work = T._two_writers(root / "lk", tool=mutant2)
        r1 = json.loads(out1) if out1.strip().startswith("{") else None
        r2 = json.loads(out2) if out2.strip().startswith("{") else None
        out["output-latch-mutant"] = {
            "rc1": rc1, "rc2": rc2,
            "reason1": (r1 or {}).get("reason"),
            "reason2": (r2 or {}).get("reason"),
            "run_id1": (r1 or {}).get("run_id"),
            "run_id2": (r2 or {}).get("run_id"),
            "same_run_id": bool(r1 and r2 and r1.get("run_id") == r2.get("run_id")),
            "refused": "output-dir-in-use" in err2,
            "archives": sorted(p.name for p in (work / "runs").iterdir() if p.is_dir()),
            "top_verdict": json.loads((work / "report.json").read_text())["verdict"],
            "pair_present": (work / "minimal.txt").exists(),
        }
    print(json.dumps(out, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
