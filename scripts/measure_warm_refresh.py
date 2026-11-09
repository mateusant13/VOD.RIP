"""Acceptance instrument for the continuous VOD-head refresher.

Counts, per platform, how many of the refresher's PLAN rows have a FRESH head
(age < warm_refresher.HEAD_REFRESH_AFTER_SEC, playlist included) and the bytes
on disk. Disk + settings only: zero network, so it can be run against the live
tree without disturbing the governor.

    py -3 -m scripts.measure_warm_refresh          # plan-row freshness
    py -3 -m scripts.measure_warm_refresh --dir     # + whole-dir totals by platform
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time
from pathlib import Path

BACKEND = Path(__file__).resolve().parent.parent / "backend"
sys.path.insert(0, str(BACKEND))
os.environ.setdefault("VODRIP_DATA_DIR", r"H:/VOD.RIP-data")


def _saved_channels() -> list:
    from deps import settings_mgr

    return list(getattr(settings_mgr.get(), "saved_channels", None) or [])


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--dir", action="store_true", help="also count the whole head dir")
    ap.add_argument("--json", action="store_true", help="machine-readable output")
    args = ap.parse_args()

    from services.preview import warm_refresher as wr
    from services.preview._state import preview_root
    from services.preview.vod_head import head_age_sec, playlist_age_sec

    plan = wr.build_plan(_saved_channels())
    out = {
        "ts": time.strftime("%Y-%m-%dT%H:%M:%S"),
        "plan": plan["stats"],
        "plan_id": plan["plan_id"],
        "fresh_after_s": wr.HEAD_REFRESH_AFTER_SEC,
        "per_platform": {},
    }
    for plat in ("Twitch", "Kick"):
        rows = [r for r in plan["rows"] if r["platform"] == plat]
        fresh = 0
        bytes_ = 0
        ages = []
        for row in rows:
            age = head_age_sec(plat, row["vid"])
            pl_age = playlist_age_sec(plat, row["vid"])
            is_fresh = (
                age is not None and age < wr.HEAD_REFRESH_AFTER_SEC
                and pl_age is not None and pl_age < wr.HEAD_REFRESH_AFTER_SEC
            )
            if is_fresh:
                fresh += 1
            if age is not None:
                ages.append(age)
        out["per_platform"][plat] = {
            "rows": len(rows),
            "fresh": fresh,
            "missing": sum(1 for _ in rows) - len(ages),
            "median_age_min": round(sorted(ages)[len(ages) // 2] / 60.0, 1) if ages else None,
        }
    if args.dir:
        head_dir = preview_root() / "vod_head"
        total = 0
        per = {}
        for path in head_dir.glob("*.bin"):
            plat = path.name.split("_")[0]
            per[plat] = per.get(plat, 0) + 1
            total += path.stat().st_size
        total += sum(p.stat().st_size for p in head_dir.glob("*.m3u8"))
        out["dir"] = {"heads": per, "bytes": total, "mb": round(total / 1e6, 1)}

    if args.json:
        print(json.dumps(out, indent=1))
    else:
        print(f"{out['ts']} plan={out['plan']['planned']} "
              f"(tw={out['plan']['candidates']['Twitch']} kick={out['plan']['candidates']['Kick']}) "
              f"deduped={out['plan']['deduped']} id={out['plan_id']}")
        for plat, row in out["per_platform"].items():
            print(f"  {plat:6s} rows={row['rows']:3d} fresh={row['fresh']:3d} "
                  f"missing={row['missing']:3d} median_age_min={row['median_age_min']}")
        if args.dir:
            print(f"  dir: {out['dir']['heads']} heads, {out['dir']['mb']} MB")
    return 0


if __name__ == "__main__":
    sys.exit(main())
