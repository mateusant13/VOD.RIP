#!/usr/bin/env python3
"""vodrip-stitch — turn research-thread events into a chaptered gallery VOD.

    python scripts/vodrip-stitch.py stitch QUERY --events events.json --json
    python scripts/vodrip-stitch.py stitch QUERY --days 7 --out-root H:/VOD.RIP-data/gallery

With ``--events`` the CLI is fully offline: it consumes the thread's event list
verbatim. Without it the thread must be produced by ``services.research.thread``;
when that verb is not present in the tree the CLI refuses with rc 3 instead of
inventing a different event shape.

Exit codes: 0 stitched · 1 no media/empty · 2 bad input · 3 typed refusal · 4 internal type error.
"""
from __future__ import annotations

import os

for _var in (
    "OMP_NUM_THREADS", "OPENBLAS_NUM_THREADS", "MKL_NUM_THREADS",
    "NUMEXPR_NUM_THREADS", "VECLIB_MAXIMUM_THREADS",
):
    os.environ.setdefault(_var, "2")

import argparse
from datetime import date, timedelta
import json
import sys
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "backend"))

from services import stitch  # noqa: E402


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="vodrip-stitch")
    sub = parser.add_subparsers(dest="command", required=True)
    sp = sub.add_parser("stitch", help="stitch thread events into a gallery video")
    sp.add_argument("query", help="original research query (receipt/label only)")
    sp.add_argument("--events", metavar="FILE", help="JSON file of thread events")
    sp.add_argument("--days", type=int, default=7, help="thread window when --events is absent")
    sp.add_argument("--platforms", default="youtube,twitch,kick")
    sp.add_argument("--quality", default=stitch.DEFAULT_QUALITY)
    sp.add_argument("--pad", type=float, default=stitch.DEFAULT_PAD_SEC)
    sp.add_argument("--out-root", default=str(stitch.DEFAULT_GALLERY_ROOT))
    sp.add_argument("--max-segments", type=int, default=stitch.MAX_SEGMENTS)
    sp.add_argument("--max-seconds", type=float, default=stitch.MAX_TOTAL_SEC)
    sp.add_argument("--codec", default="copy", help="copy or an ffmpeg H.264 encoder")
    sp.add_argument("--json", action="store_true", help="print the full receipt as JSON")
    return parser


def _thread_events(query: str, days: int, platforms: str) -> list[dict]:
    from services import research

    thread = getattr(research, "thread", None)
    if not callable(thread):
        raise stitch.StitchError(
            "services.research.thread is not available in this tree; pass --events FILE",
            code_detail="thread_unavailable",
        )
    platforms = [p.strip().lower() for p in platforms.split(",") if p.strip()]
    unique = list(dict.fromkeys(platforms))
    today = date.today()
    payload = thread(
        q=query,
        platform=unique[0] if len(unique) == 1 else None,
        date_from=(today - timedelta(days=days)).isoformat(),
        date_to=today.isoformat(),
    )
    if len(unique) == 1:
        return list(payload.get("events") or [])
    wanted = set(unique)
    return [e for e in payload.get("events") or [] if str(e.get("platform") or "").lower() in wanted]


def _dump(receipt: dict[str, Any], args: argparse.Namespace) -> None:
    if args.json:
        print(json.dumps(receipt, ensure_ascii=False, sort_keys=True))
        return
    print(f"gallery/{receipt['id']}  {receipt['total_sec']:.1f}s  {receipt['codec_mode']}")
    print(f"  video={receipt['video']}")
    for chapter in receipt["chapters"]:
        print(
            f"  h{chapter['hour']:02d} {chapter['start_sec']:.0f}-{chapter['end_sec']:.0f}s "
            f"{len(chapter['events'])} event(s) {chapter['title']}"
        )
    print(
        f"  segments={receipt['stats']['segments']} "
        f"cache_hits={receipt['stats']['cache_hits']}"
    )


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(sys.argv[1:] if argv is None else argv)
    try:
        if args.events:
            data = json.loads(Path(args.events).read_text("utf8"))
            events = list(data["events"] if isinstance(data, dict) else data)
        else:
            events = _thread_events(args.query, args.days, args.platforms)
        receipt = stitch.stitch_events(
            events,
            out_root=args.out_root,
            quality=args.quality,
            pad=args.pad,
            max_segments=args.max_segments,
            max_total_sec=args.max_seconds,
            codec=args.codec,
        )
    except stitch.NoMediaError as exc:
        print(f"NO MEDIA: {exc}", file=sys.stderr)
        return 1
    except stitch.StitchLimitExceeded as exc:
        print(f"REFUSED {exc.code}: {exc}", file=sys.stderr)
        return 3
    except stitch.StitchError as exc:
        print(f"REFUSED {exc.details.get('code_detail', exc.code)}: {exc}", file=sys.stderr)
        return 3
    except TypeError as exc:
        print(f"INTERNAL TYPE ERROR: {exc}", file=sys.stderr)
        return 4
    except (OSError, ValueError, KeyError) as exc:
        print(f"BAD INPUT: {exc}", file=sys.stderr)
        return 2
    _dump(receipt, args)
    return 0 if receipt["stats"]["segments"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
