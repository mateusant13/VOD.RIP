"""How much of each warm-head store is inside its SERVING TTL, right now.

The two stores age on different clocks and only one of them is on the click path:

  prog_head  (YouTube)  `prog_head._PROG_HEAD_TTL_SEC` = 7 d   — a captured head
                        answers a click for as long as the `clen`/`lmt` it
                        recorded still match the live file.
  vod_head   (Twitch/Kick) `vod_head._VOD_HEAD_TTL_SEC` = 24 h.

A head PAST its TTL is not served (`ready=false`), so its rows are cold even
though the bytes are on disk. This prints, per store: metas, bytes, how many are
inside the TTL, the median age, and how many were written in the last hour / 6 h /
24 h — the last three are what say whether the refresher is CONVERGING (writing
new heads) or idle.

    pythonw.exe scripts/hidden-py.py --cpu 20 scripts/warm-store-ages.py
    pythonw.exe scripts/hidden-py.py --cpu 20 scripts/warm-store-ages.py --json

Read-only: stat() per `.bin`, no network, no settings. One directory each.
"""

from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "backend"))


def _stores(root: Path) -> dict:
    from services.preview.prog_head import _PROG_HEAD_TTL_SEC
    from services.preview.vod_head import _VOD_HEAD_TTL_SEC

    return {
        "prog_head": (root / "prog_head", float(_PROG_HEAD_TTL_SEC)),
        "vod_head": (root / "vod_head", float(_VOD_HEAD_TTL_SEC)),
    }


def measure(root: Path) -> dict:
    now = time.time()
    out: dict = {"root": str(root), "stores": {}}
    for name, (path, ttl) in _stores(root).items():
        ages: list = []
        total = 0
        for entry in path.glob("*.bin"):
            try:
                stat = entry.stat()
            except OSError:  # a head being rewritten can vanish mid-walk
                continue
            ages.append(now - stat.st_mtime)
            total += stat.st_size
        ages.sort()
        fresh = sum(1 for age in ages if age <= ttl)
        out["stores"][name] = {
            "ttl_s": ttl,
            "metas": len(ages),
            "bytes": total,
            "fresh": fresh,
            "stale": len(ages) - fresh,
            "median_age_h": round(ages[len(ages) // 2] / 3600.0, 1) if ages else 0.0,
            "last_1h": sum(1 for age in ages if age <= 3600.0),
            "last_6h": sum(1 for age in ages if age <= 6 * 3600.0),
            "last_24h": sum(1 for age in ages if age <= 24 * 3600.0),
        }
    return out


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument(
        "--root",
        default=None,
        help="preview data root (default: the app's own preview_root())",
    )
    ap.add_argument("--json", action="store_true", help="machine-readable body")
    args = ap.parse_args()

    if args.root:
        root = Path(args.root)
    else:
        from services.preview._state import preview_root

        root = Path(preview_root())

    data = measure(root)
    if args.json:
        print(json.dumps(data, indent=2))
        return 0
    for name, s in data["stores"].items():
        pct = 100.0 * s["fresh"] / s["metas"] if s["metas"] else 0.0
        print(
            f"{name}: metas={s['metas']} bytes={s['bytes'] / 1e6:.1f}MB "
            f"fresh(<= {s['ttl_s'] / 3600:.0f}h)={s['fresh']} ({pct:.0f}%) "
            f"stale={s['stale']} median={s['median_age_h']}h "
            f"last1h={s['last_1h']} last6h={s['last_6h']} last24h={s['last_24h']}"
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
