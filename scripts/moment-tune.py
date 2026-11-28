#!/usr/bin/env python
"""Run the un-chew pass over real broadcasts and print the tuning it proposes.

The loop this closes:

  detect  ->  audit_dropped  ->  propose_tuning  ->  a settings payload

`moments.audit_dropped` reports what the detector kept, what it refused and how
close each uncovered region came to the floor; `moment_tuning_report.propose_tuning`
turns N of those reports into bounded, evidence-carrying deltas. Nothing here
writes settings: the last line is the exact `moments_tuning` payload to POST to
`/api/settings`, which the owner (or a later lane) applies deliberately.

Usage:
  python scripts/moment-tune.py --lives 6
  python scripts/moment-tune.py --videos twitch:twitch-live-cellbit-1795289737000 --json

Exit codes:
  0  proposals printed (confident or not)
  2  every broadcast was unmeasurable (no duration, no chat) - CANNOT-MEASURE
"""
from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path

BACKEND = Path(__file__).resolve().parent.parent / "backend"
if str(BACKEND) not in sys.path:
    sys.path.insert(0, str(BACKEND))


def _lives(limit: int) -> list[tuple[str, str]]:
    """The broadcasts with the most chat: the ones a tuning claim must survive."""
    from services import archive_db as db

    rows = db.query(
        "SELECT m.platform, m.video_id, COUNT(*) AS n FROM messages m "
        "WHERE m.offset_sec IS NOT NULL "
        "GROUP BY m.platform, m.video_id ORDER BY n DESC LIMIT ?",
        (max(1, limit),),
    )
    # Same PLATFORM:VIDEO_ID spelling the --videos flag takes, so one loop
    # downstream handles both sources.
    return [f"{r[0]}:{r[1]}" for r in rows]

# A verdict names the knob it speaks to in its free-text note, e.g.
# "z_high_pct: this highlight should never have been kept". A note that names
# no knob lands in `unattributed` rather than being dropped: the support line
# must reconcile with the stored population.
_UNATTRIBUTED = "unattributed"


def _verdict_knob(note: str | None, knobs: list[str]) -> str:
    text = (note or "").lower()
    for knob in knobs:
        if re.search(rf"\b{re.escape(knob.lower())}\b", text):
            return knob
    return _UNATTRIBUTED


def verdict_support(videos: list[str], knobs: list[str]) -> dict:
    """Read the labelled population. Never writes a verdict or a threshold."""
    from services import archive_db as db

    by_knob: dict[str, dict[str, int]] = {}
    keep = 0
    reject = 0
    for target in videos:
        platform, _, video_id = target.partition(":")
        if not platform or not video_id:
            continue
        for row in db.moment_verdicts_for(platform, video_id):
            verdict = str(row.get("verdict") or "")
            if verdict not in ("keep", "reject"):
                continue
            if verdict == "keep":
                keep += 1
            else:
                reject += 1
            knob = _verdict_knob(row.get("note"), knobs)
            cell = by_knob.setdefault(knob, {"keep": 0, "reject": 0})
            cell[verdict] += 1
    return {"keep": keep, "reject": reject, "by_knob": by_knob}


def report_verdict_support(
    videos: list[str], knobs: list[str]
) -> tuple[dict, list[dict]]:
    """Print per-knob support; a tightening rule needs at least one reject."""
    support = verdict_support(videos, knobs)
    print(
        f"moment-tune: verdict support overall: keep {support['keep']} / "
        f"reject {support['reject']}",
        file=sys.stderr,
    )
    rules = []
    for knob in sorted(support["by_knob"]):
        cell = support["by_knob"][knob]
        print(
            f"moment-tune: verdict support {knob}: keep {cell['keep']} / "
            f"reject {cell['reject']}",
            file=sys.stderr,
        )
        if cell["reject"]:
            rules.append(
                {"tunable": knob, "direction": "tighten", "support": cell["reject"]}
            )
    if not support["reject"]:
        print(
            "moment-tune: no reject spans - tightening rules refused "
            "(no labelled evidence)",
            file=sys.stderr,
        )
        return support, []
    for rule in rules:
        print(
            f"moment-tune: rule {rule['direction']} {rule['tunable']} "
            f"support={rule['support']}",
            file=sys.stderr,
        )
    return support, rules


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--lives", type=int, default=6,
                        help="how many chat-heaviest broadcasts to read (default 6)")
    parser.add_argument("--videos", action="append", default=[],
                        metavar="PLATFORM:VIDEO_ID",
                        help="read exactly these broadcasts instead of the chat-heaviest")
    parser.add_argument("--min-support", type=int, default=3,
                        help="broadcasts a rule must cite before it is confident (default 3)")
    parser.add_argument("--json", action="store_true", help="print the raw result")
    args = parser.parse_args(argv)

    from services import moments
    from services.moment_tuning_report import propose_tuning

    targets = args.videos or _lives(args.lives)
    if not targets:
        print("moment-tune: CANNOT-MEASURE - no broadcast with chat in this archive", file=sys.stderr)
        return 2

    reports = []
    checked = []
    for target in targets:
        platform, _, video_id = target.partition(":")
        if not platform or not video_id:
            print(f"moment-tune: refusing {target!r}: expected PLATFORM:VIDEO_ID", file=sys.stderr)
            continue
        report = moments.detect_dropped(platform, video_id)
        if "summary" not in report:
            print(f"moment-tune: skipped {target}: {report.get('note', 'no payload')}", file=sys.stderr)
            continue
        summary = report["summary"]
        checked.append(
            {
                "video": target,
                "kept_spans": summary["kept_spans"],
                "covered_pct": summary["covered_pct"],
                "gap_regions": summary["gap_regions"],
                "thresholds": report["thresholds"],
            }
        )
        reports.append(report)
        print(
            f"moment-tune: {target} kept={summary['kept_spans']} "
            f"covered={summary['covered_pct']}% gaps={summary['gap_regions']}",
            file=sys.stderr,
        )

    if not reports:
        print("moment-tune: CANNOT-MEASURE - no broadcast produced a dropped report", file=sys.stderr)
        return 2

    result = propose_tuning(reports, min_support=args.min_support)
    knobs = sorted(
        {item["tunable"] for item in result.get("proposals", [])}
        | set(moments.TUNABLE_DEFAULTS)
    )
    support, verdict_rules = report_verdict_support(targets, knobs)
    payload = {
        "checked": checked,
        "proposals": result.get("proposals", []),
        "verdict_support": support,
        "verdict_rules": verdict_rules,
    }
    if result.get("reason"):
        payload["reason"] = result["reason"]

    if args.json:
        print(json.dumps(payload, indent=2, sort_keys=True))
        return 0

    print(f"\nbroadcasts read: {len(reports)}")
    print(f"verdict support: keep {support['keep']} / reject {support['reject']}")
    for row in checked:
        print(
            f"  {row['video']}: {row['kept_spans']} spans, {row['covered_pct']}% covered, "
            f"{row['gap_regions']} gap regions"
        )
    proposals = result.get("proposals", [])
    if not proposals:
        print(f"no proposal: {result.get('reason', 'no rule found evidence')}")
        return 0
    print()
    for item in proposals:
        mark = "confident" if item["confident"] else "weak"
        print(
            f"  {item['tunable']}: {item['suggested_value']} "
            f"[{mark}, {item['support']}/{item['total_broadcasts']}]"
        )
        print(f"    {item['evidence']}")
    # The proposal is a bounded relative delta; the value to POST is that delta
    # applied to what the detector resolves today, so the payload names a real
    # number without the report inventing one.
    current = moments.resolve_tunables()
    suggested = {}
    for item in proposals:
        if not item["confident"]:
            continue
        delta = (item.get("suggested_value") or {}).get("relative_delta")
        base = current.get(item["tunable"])
        if delta is None or not isinstance(base, (int, float)):
            continue
        value = base * (1.0 + float(delta))
        suggested[item["tunable"]] = round(value, 4)
    if suggested:
        print("\napply with: POST /api/settings  {\"moments_tuning\": "
              f"{json.dumps(suggested, sort_keys=True)}}}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
