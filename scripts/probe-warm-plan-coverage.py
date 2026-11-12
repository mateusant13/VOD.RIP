"""Warm-plan coverage probe: `fresh_playable_rows` vs `planned_rows`, per channel.

Why (measured 2026-11-09): the warm plan read `settings.saved_channels[].vodVideos`
— whatever the CLIENT last fetched — so it carried 262 expired Twitch VODs and
MISSED whole platforms (`lubu`: 170 Twitch rows, 0 Kick rows, while
`kick.com/lubu` answered 10+). "Newest 8 per platform per channel" was therefore
unreachable, and the claim "every channel/platform with 8 playable rows plans 8"
had no instrument that could print both halves of the comparison.

What it does, in this order:
  1. COPIES the settings file into a scratch app-data dir — the owner's real
     settings are never opened for writing (the probe refuses if the scratch
     copy is missing).
  2. prints the BEFORE plan from the copy (the stale list).
  3. refreshes every channel's list from the platforms through
     `warm_refresher.refresh_channel_lists` (the same `list_channel_videos_sync`
     the channel route calls) and prints the AFTER plan.
  4. prints one row per (channel, platform):
        fresh_playable_rows = rows the platform's OWN list returned just now
        planned_rows        = rows the warm plan holds for it

`fresh_playable_rows` can never be counted from the saved list: the whole defect
is that the saved list disagrees with the platform's, so the probe fetches.

    py -3 scripts/probe-warm-plan-coverage.py               # all saved channels
    py -3 scripts/probe-warm-plan-coverage.py --max-channels 2   # bounded run
    py -3 scripts/probe-warm-plan-coverage.py --json

Heavy (one request per channel per platform): run it under the box's ceiling —
``PYTHONPATH=I:/!watcher py -3 -m watcher run --cpu 40 -- py -3 scripts/probe-warm-plan-coverage.py``
"""
from __future__ import annotations

import argparse
import json
import os
import shutil
import sys
import tempfile
import time
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "backend"))


def _scratch_env() -> Path:
    """Point every store at a scratch tree seeded from the owner's settings."""
    root = Path(tempfile.mkdtemp(prefix="warm-plan-probe-"))
    app_data = root / "VOD.RIP"
    app_data.mkdir(parents=True, exist_ok=True)
    real = Path(os.environ.get("APPDATA", "")) / "VOD.RIP" / "settings.json"
    if not real.is_file():
        raise SystemExit(f"no settings file at {real}")
    shutil.copy2(real, app_data / "settings.json")
    os.environ["VODRIP_APP_DATA"] = str(app_data)
    os.environ.setdefault("VODRIP_DATA_DIR", str(root / "data"))
    os.environ.setdefault("VODRIP_CACHE_DIR", str(root / "cache"))
    os.environ["VODRIP_VOD_WARM_STATE"] = str(root / "data" / "warm-state.json")
    return root


def _saved_channels() -> list[dict]:
    from deps import settings_mgr

    return list(getattr(settings_mgr.get(), "saved_channels", None) or [])


def _per_platform(plan_rows: list[dict], channels: list[dict]) -> dict:
    """{(channel name, platform): planned count} — keyed exactly like the report."""
    by_chan: dict[str, dict[str, int]] = {}
    for row in plan_rows:
        slot = by_chan.setdefault(row["channel"], {})
        slot[row["platform"]] = slot.get(row["platform"], 0) + 1
    return by_chan


def _playable(channels: list[dict], now_s: float) -> dict:
    """{(channel, platform): rows the platform's own list offers AND that can be
    warmed — the SAME rule the planner applies (`_is_warmable_row`,
    `_past_retention`, and a parseable VOD identity). A synthetic/undated row
    with a non-VOD url is not a playable VOD and must not inflate the
    denominator."""
    from services.preview import warm_refresher as WR
    from services.preview.vod_head import vod_identity

    out: dict[tuple[str, str], int] = {}
    for chan in channels:
        name = str(chan.get("displayName") or chan.get("id") or "").strip()
        counts: dict[str, int] = {}
        for row in chan.get("vodVideos") or []:
            plat = WR._platform_name((row or {}).get("platform"))
            if plat is None:
                continue
            if not WR._is_warmable_row(row):
                continue
            if WR._past_retention(row, plat, now_s):
                continue
            if not vod_identity(str(row.get("url") or ""), plat):
                continue
            counts[plat] = counts.get(plat, 0) + 1
        for plat, n in counts.items():
            out[(name, plat)] = n
    return out


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--max-channels", type=int, default=0,
                    help="0 = every saved channel (the coverage claim needs all)")
    ap.add_argument("--json", action="store_true")
    args = ap.parse_args()

    os.environ.setdefault("VODRIP_NO_DAEMONS", "1")
    root = _scratch_env()
    from services.preview import warm_refresher as WR
    import hashlib

    owner_settings = Path(os.environ.get("APPDATA", "")) / "VOD.RIP" / "settings.json"
    scratch_settings = Path(os.environ["VODRIP_APP_DATA"]) / "settings.json"

    def _sha(path: Path) -> str:
        return hashlib.sha256(path.read_bytes()).hexdigest() if path.is_file() else ""

    owner_sha_before = _sha(owner_settings)
    scratch_sha_before = _sha(scratch_settings)

    now = time.time()
    before_channels = _saved_channels()
    before = WR.build_plan(before_channels, now=now)

    started = time.time()
    summary = WR.refresh_channel_lists(
        max_channels=args.max_channels or 10 ** 6, force=True, now=now
    )
    elapsed = time.time() - started

    after_channels = _saved_channels()
    after = WR.build_plan(after_channels, now=now)

    playable = _playable(after_channels, now)
    planned_before = _per_platform(before["rows"], before_channels)
    planned_after = _per_platform(after["rows"], after_channels)
    # A `fresh_playable_rows` number is only FRESH for a pair this run fetched
    # from the platform: for every other pair the denominator would be read from
    # the same stale list the defect is about, so those pairs are SKIP, not OK.
    name_by_id = {
        str(ch.get("id") or ch.get("displayName") or "").strip():
        str(ch.get("displayName") or ch.get("id") or "").strip()
        for ch in after_channels
    }
    fetched_pairs = set()
    for key in summary.get("refreshed") or []:
        cid, _, plat = key.rpartition("|")
        fetched_pairs.add((name_by_id.get(cid, cid), plat))
    failed_pairs = set()
    for key in summary.get("failed") or []:
        cid, _, plat = key.rpartition("|")
        failed_pairs.add((name_by_id.get(cid, cid), plat))

    pairs: list[tuple[str, str]] = []
    for chan in after_channels:
        name = str(chan.get("displayName") or chan.get("id") or "").strip()
        for plat in ("Twitch", "Kick"):
            slug = (chan.get("kickSlug" if plat == "Kick" else "twitchSlug")
                    or chan.get("twitchSlug" if plat == "Kick" else "kickSlug") or "")
            if not str(slug).strip() and (name, plat) not in playable:
                continue
            pairs.append((name, plat))

    report = {
        "scratch": str(root),
        "elapsed_s": round(elapsed, 1),
        "fetch_seam": "default (kick_api_service/twitch_gql_service.list_channel_videos_sync)",
        "owner_settings_sha256_before": owner_sha_before,
        "owner_settings_sha256_after": _sha(owner_settings),
        "owner_settings_untouched": _sha(owner_settings) == owner_sha_before,
        "scratch_settings_written": _sha(scratch_settings) != scratch_sha_before,
        "fetch_failed_pairs": sorted(f"{n}|{p}" for n, p in failed_pairs),
        "refresh": {k: v for k, v in summary.items() if k != "refreshed"},
        "before": {"planned": before["stats"]["planned"],
                   "expired": before["stats"].get("expired", 0)},
        "after": {"planned": after["stats"]["planned"],
                  "expired": after["stats"].get("expired", 0)},
        "rows": [],
    }
    for name, plat in sorted(pairs):
        play = playable.get((name, plat))
        row = {
            "channel": name,
            "platform": plat,
            "fetched": (name, plat) in fetched_pairs,
            "fetch_failed": (name, plat) in failed_pairs,
            "fresh_playable_rows": play,
            "planned_before": (planned_before.get(name) or {}).get(plat, 0),
            "planned_after": (planned_after.get(name) or {}).get(plat, 0),
        }
        if row["fetch_failed"] or not row["fetched"]:
            row["ok"] = None  # unverified this run — NOT a pass
        elif (play or 0) >= WR.PLAN_PER_PLATFORM:
            # The claim: a platform with 8 playable rows plans 8. Fewer planned
            # rows here are a real miss.
            row["ok"] = row["planned_after"] >= WR.PLAN_PER_PLATFORM
        else:
            # Fewer than 8 exist, so the by-design cross-platform dedupe
            # (`same_warm_stream`: a stream live on Twitch AND Kick is warmed
            # once) may legitimately plan fewer. INFO, not a verdict.
            row["ok"] = None
        report["rows"].append(row)

    failing = [r for r in report["rows"] if r["ok"] is False]
    report["pairs"] = len(report["rows"])
    report["verified_pairs"] = sum(1 for r in report["rows"] if r["ok"] is not None)
    report["failing_pairs"] = len(failing)

    if args.json:
        print(json.dumps(report, indent=2, ensure_ascii=False))
    else:
        print(f"scratch        : {report['scratch']}")
        print(f"refresh        : {report['refresh']} in {report['elapsed_s']}s")
        print(f"plan before    : {report['before']}")
        print(f"plan after     : {report['after']}")
        print(f"fetch seam     : {report['fetch_seam']}")
        print(f"owner settings : sha256 {report['owner_settings_sha256_before'][:16]}… "
              f"untouched={report['owner_settings_untouched']}")
        print(f"scratch write  : settings.json written={report['scratch_settings_written']}")
        print(f"fetch failures : {len(report['fetch_failed_pairs'])} pairs "
              f"(wrote nothing for them: {report['refresh']['wrote_channels']} channels written "
              f"of {report['refresh']['channels']} touched)")
        print(f"{'channel':<26}{'platform':<9}{'playable':>9}{'before':>8}{'after':>7}  status")
        for row in report["rows"]:
            play = row["fresh_playable_rows"]
            status = ("SKIP" if row["ok"] is None
                      else ("OK" if row["ok"] else "RED"))
            if row["fetch_failed"]:
                status = "FETCH_FAILED"
            print(
                f"{row['channel'][:25]:<26}{row['platform']:<9}"
                f"{'-' if play is None else play:>9}"
                f"{row['planned_before']:>8}{row['planned_after']:>7}"
                f"  {status}"
            )
        print(f"pairs={report['pairs']} verified={report['verified_pairs']} "
              f"failing={report['failing_pairs']}")
    return 0 if not failing else 1


if __name__ == "__main__":
    raise SystemExit(main())
