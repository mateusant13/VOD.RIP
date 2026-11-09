"""Acceptance instrument for the continuous VOD-head refresher.

Counts, per platform, how many of the refresher's PLAN rows have a FRESH head
(age < warm_refresher.HEAD_REFRESH_AFTER_SEC, playlist included) and the bytes
on disk. Disk + settings only: zero network, so it can be run against the live
tree without disturbing the governor.

    py -3 -m scripts.measure_warm_refresh          # plan-row freshness
    py -3 -m scripts.measure_warm_refresh --dir     # + whole-dir totals by platform
    py -3 -m scripts.measure_warm_refresh --coverage  # the OWNER's population:
                                          # newest 8 rows of EACH platform of
                                          # EACH saved channel, per platform,
                                          # warm vs cold against the disk.

`--coverage` is the only mode that answers the requirement itself ("the last 8
videos of each platform of each channel are warm"): the plan modes answer what
the refresher intends, and an intention is not a coverage number.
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
    ap.add_argument("--coverage", action="store_true",
                    help="newest 8 per platform per channel: warm vs cold on disk")
    args = ap.parse_args()

    if args.coverage:
        return _coverage(as_json=args.json)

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


def _newest_per_platform(channel: dict, limit: int) -> dict:
    """Newest *limit* rows of each platform the channel carries.

    Ordered by `created_at` DESC, exactly the order the grid shows, and the same
    population the client's warm planner builds (`WARM_PER_PLATFORM_LIMIT`, 8).
    """
    rows = list(channel.get("vodVideos") or [])
    rows.sort(key=lambda r: str(r.get("created_at") or ""), reverse=True)
    out: dict = {}
    for row in rows:
        plat = row.get("platform")
        if not plat or not row.get("id"):
            continue
        bucket = out.setdefault(plat, [])
        if len(bucket) < limit:
            bucket.append(row)
    return out


def _coverage(as_json: bool = False) -> int:
    """Warm coverage of the OWNER's population, per platform. Disk only."""
    from services.preview.prog_head import _prog_head_status
    from services.preview.vod_head import head_age_sec, playlist_age_sec

    from services.preview import warm_refresher as wr

    per_platform: dict = {}
    per_channel: list = []
    for channel in _saved_channels():
        cid = channel.get("id") or channel.get("displayName") or "?"
        per = _newest_per_platform(channel, wr.PLAN_PER_PLATFORM)
        for plat, rows in per.items():
            agg = per_platform.setdefault(plat, {"target": 0, "warm": 0, "missing": 0, "stale": 0})
            warm = 0
            for row in rows:
                vid = str(row["id"])
                agg["target"] += 1
                if plat == "YouTube":
                    st = _prog_head_status(vid)
                    if st and (st.get("seconds") or 0) > 0:
                        warm += 1
                        agg["warm"] += 1
                    else:
                        agg["missing"] += 1
                    continue
                age = head_age_sec(plat, vid)
                pl_age = playlist_age_sec(plat, vid)
                if age is None:
                    agg["missing"] += 1
                elif pl_age is None or pl_age > wr.HEAD_REFRESH_AFTER_SEC:
                    agg["stale"] += 1
                else:
                    agg["warm"] += 1
                    warm += 1
            per_channel.append({"channel": cid, "platform": plat,
                                "target": len(rows), "warm": warm})

    short = [c for c in per_channel if c["warm"] < c["target"]]
    out = {
        "ts": time.strftime("%Y-%m-%dT%H:%M:%S"),
        "limit_per_platform": wr.PLAN_PER_PLATFORM,
        "channels": len(_saved_channels()),
        "per_platform": per_platform,
        "incomplete_channel_platform_pairs": len(short),
        "worst": sorted(short, key=lambda c: c["warm"] - c["target"])[:10],
    }
    if as_json:
        print(json.dumps(out, indent=1))
        return 0
    print(f"{out['ts']} coverage: {out['channels']} channel(s), newest "
          f"{out['limit_per_platform']} per platform")
    for plat in sorted(per_platform):
        agg = per_platform[plat]
        pct = 100.0 * agg["warm"] / agg["target"] if agg["target"] else 0.0
        print(f"  {plat:8s} target={agg['target']:4d} warm={agg['warm']:4d} ({pct:5.1f}%) "
              f"missing={agg['missing']:4d} stale={agg['stale']:3d}")
    print(f"  incomplete (channel,platform) pairs: {len(short)}")
    for row in out["worst"]:
        print(f"    {row['channel']:14s} {row['platform']:8s} {row['warm']}/{row['target']}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
