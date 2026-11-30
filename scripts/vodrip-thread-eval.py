#!/usr/bin/env python3
"""Grade research.thread against the independent research.raw_hits gold arm.

Both arms read the SAME archive, the SAME channel/window and the SAME 60 s
buckets. There is no average across platforms: every printed line is one
(arm, platform) cell, so a strong YouTube arm cannot hide a weak Kick arm.

Clips are counted as hints only. A bucket without a clip is still an event;
a clip never promotes a non-event into the gold set.

Exit codes: 0 measured, 1 no thread events, 2 usage, 3 cannot measure
(small/off-root DB, missing thread API, or read failure).
"""
from __future__ import annotations

import os

# Pin BLAS before anything numeric is imported. The app does this at boot; a
# hand-launched evaluation must carry the same ceiling.
for _var in (
    "OMP_NUM_THREADS", "OPENBLAS_NUM_THREADS", "MKL_NUM_THREADS",
    "NUMEXPR_NUM_THREADS", "VECLIB_MAXIMUM_THREADS",
):
    os.environ.setdefault(_var, "2")

import argparse
import json
import sqlite3
import sys
from datetime import date, timedelta
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "backend"))
BACKEND = Path(os.environ.get("VODRIP_THREAD_EVAL_BACKEND", str(ROOT / "backend")))
sys.path.insert(0, str(BACKEND))

BUCKET_SEC = 60
EXPLICIT_DB: str | None = None
MIN_ARCHIVE_BYTES = 1024 ** 3
H_DATA_ROOT = Path("H:/VOD.RIP-data")
DB_GUARD_WARNING = "DB GUARD WARNING"
MAX_MISSING_SHOWN = 3

def extract_db_option(argv: list[str]) -> list[str]:
    """Accept --db PATH / --db=PATH before or after the query.

    VODRIP_THREAD_EVAL_BACKEND may point validation at a real research module
    in another lane tree; returned values are never mocked.
    """
    global EXPLICIT_DB
    EXPLICIT_DB = None
    rest: list[str] = []
    i = 0
    while i < len(argv):
        tok = argv[i]
        if tok == "--db":
            if i + 1 >= len(argv):
                print("thread-eval: --db needs a PATH", file=sys.stderr)
                raise SystemExit(2)
            value = argv[i + 1]
            i += 2
        elif tok.startswith("--db="):
            value = tok.split("=", 1)[1]
            i += 1
        else:
            rest.append(tok)
            i += 1
            continue
        if not value:
            print("thread-eval: --db needs a PATH", file=sys.stderr)
            raise SystemExit(2)
        EXPLICIT_DB = value
        os.environ["VODRIP_ARCHIVE_DB"] = value
    return rest


def db_guard(path: Path) -> bool:
    """Refuse a small DB or one outside the live H: data root."""
    try:
        size = path.stat().st_size if path.exists() else 0
    except OSError:
        size = 0
    try:
        on_root = path.resolve().is_relative_to(H_DATA_ROOT.resolve())
    except OSError:
        on_root = False
    if size >= MIN_ARCHIVE_BYTES and on_root:
        return True
    print(
        f"thread-eval {DB_GUARD_WARNING}: refusing archive '{path}' "
        f"(size={size} bytes, {size / MIN_ARCHIVE_BYTES:.3f} GiB); "
        f"expected >=1 GiB under {H_DATA_ROOT}. "
        "Pass --db PATH pointing at the live archive.",
        file=sys.stderr,
    )
    return False


def window(days: float, today: date | None = None) -> tuple[str, str]:
    """Inclusive [since, to] strings shared by BOTH arms."""
    end = today or date.today()
    start = end - timedelta(days=max(0, int(days)))
    return start.isoformat(), end.isoformat()


def key(hit: dict[str, Any]) -> tuple[str, str, int]:
    """60 s bucket identity; both arms are normalised through this function."""
    return (
        str(hit["platform"]), str(hit["video_id"]),
        int(float(hit.get("start_sec") or 0.0) // BUCKET_SEC) * BUCKET_SEC,
    )


def _clip_keys(db: str, keys: set[tuple[str, str, int]]) -> set[tuple[str, str, int]]:
    """Clip buckets that are a HINT for an existing event, never a filter."""
    if not keys:
        return set()
    try:
        conn = sqlite3.connect(f"file:{db}?mode=ro", uri=True, timeout=10.0)
    except sqlite3.Error:
        return set()
    try:
        cols = {str(r[1]) for r in conn.execute("PRAGMA table_info(clips)").fetchall()}
        if not {"platform", "video_id", "start_sec"} <= cols:
            return set()
        found: set[tuple[str, str, int]] = set()
        for platform in sorted({k[0] for k in keys}):
            rows = conn.execute(
                "SELECT video_id, start_sec FROM clips WHERE platform = ? LIMIT 2000",
                (platform,),
            ).fetchall()
            for video_id, start_sec in rows:
                candidate = (platform, str(video_id),
                             int(float(start_sec or 0) // BUCKET_SEC) * BUCKET_SEC)
                if candidate in keys:
                    found.add(candidate)
        return found
    except sqlite3.Error:
        return set()
    finally:
        conn.close()


def _score(pred: set[tuple[str, str, int]], gold: set[tuple[str, str, int]]) -> dict[str, Any]:
    both = pred & gold
    precision = round(len(both) / len(pred), 4) if pred else 0.0
    recall = round(len(both) / len(gold), 4) if gold else 0.0
    f1 = round(2 * precision * recall / (precision + recall), 4) if precision + recall else 0.0
    return {
        "precision": precision, "recall": recall, "f1": f1,
        "gold": len(gold), "predicted": len(pred), "shared": len(both),
        "missing": sorted(gold - pred), "bloat": sorted(pred - gold),
    }


def compare(
    query: str,
    *,
    db: str,
    channel: str = "cellbitlives",
    platform: str | None = None,
    days: float = 7.0,
    since: str | None = None,
    to: str | None = None,
    window_sec: float = 1800.0,
    max_hops: int = 12,
    use_vector: bool = False,
    limit: int = 500,
    refresh: bool = True,
) -> dict[str, Any]:
    """Run both real arms on one archive and return per-(arm, platform) rows."""
    os.environ["VODRIP_ARCHIVE_DB"] = str(db)
    os.environ.setdefault("VODRIP_RESEARCH_INDEX_DB", str(Path(db).with_name("research-index.db")))
    try:
        from services import research
    except ImportError as exc:
        raise RuntimeError(f"CANNOT-MEASURE: research module unavailable: {exc}") from exc
    if not hasattr(research, "thread"):
        raise RuntimeError("CANNOT-MEASURE: research.thread is not available")

    bounds = dict(platform=platform, channel=channel, date_from=since, date_to=to)
    thread_payload = research.thread(
        query, window_sec=window_sec, max_hops=max_hops,
        use_vector=use_vector, refresh=refresh, **bounds,
    )
    raw_payload = research.raw_hits(query, limit=limit, **bounds)

    # Gold is the independent raw scan. Both arms are reduced to identical
    # 60 s bucket keys before any metric is computed.
    gold: dict[str, set[tuple[str, str, int]]] = {}
    for hit in raw_payload.get("hits", []):
        k = key(hit)
        gold.setdefault(k[0], set()).add(k)
    thread_keys: dict[str, set[tuple[str, str, int]]] = {}
    for event in thread_payload.get("events", []):
        k = key(event)
        thread_keys.setdefault(k[0], set()).add(k)
    raw_keys = {p: set(v) for p, v in gold.items()}

    all_keys = set().union(*gold.values(), *thread_keys.values()) if (gold or thread_keys) else set()
    clips = _clip_keys(str(db), all_keys)

    rows: list[dict[str, Any]] = []
    for arm, predicted in (("thread", thread_keys), ("raw", raw_keys)):
        for platform_name in sorted(set(predicted) | set(gold)):
            scores = _score(predicted.get(platform_name, set()), gold.get(platform_name, set()))
            rows.append({
                "arm": arm, "platform": platform_name,
                **scores,
                "missing_events": [f"{v}@{s}s" for _, v, s in scores["missing"][:MAX_MISSING_SHOWN]],
                "bloat_events": [f"{v}@{s}s" for _, v, s in scores["bloat"][:MAX_MISSING_SHOWN]],
                "clips": len(predicted.get(platform_name, set()) & clips),
            })
    return {
        "query": query, "archive": str(db), "bucket_sec": BUCKET_SEC,
        "channel": channel, "days": days, "since": since, "to": to,
        "terms": raw_payload.get("terms", []),
        "scope": thread_payload.get("scope", {}),
        "thread_stats": thread_payload.get("stats", {}),
        "thread_status": thread_payload.get("status"),
        "clip_buckets": len(clips), "clips_are_hints_only": True,
        "gold_hits": sum(len(v) for v in gold.values()),
        "rows": rows,
        "gold_keys": sorted(k for keys in gold.values() for k in keys),
        "thread_keys": sorted(k for keys in thread_keys.values() for k in keys),
        "wall_s": round(float(thread_payload.get("wall_s") or 0.0)
                        + float(raw_payload.get("wall_s") or 0.0), 3),
    }


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="vodrip-thread-eval")
    p.add_argument("query", help="question answered by both arms")
    p.add_argument("--db", metavar="PATH", help="explicit archive DB path (required)")
    p.add_argument("--channel", default="cellbitlives", help="channel family (default cellbitlives)")
    p.add_argument("--platform", help="optional explicit platform filter (ledgered in scope)")
    p.add_argument("--days", type=float, default=7.0, help="lookback window in days (default 7)")
    p.add_argument("--since", help="YYYY-MM-DD inclusive; overrides --days")
    p.add_argument("--to", help="YYYY-MM-DD inclusive; overrides --days")
    p.add_argument("--window", type=float, default=1800.0, help="thread wall-clock window (s)")
    p.add_argument("--hops", type=int, default=12, help="max thread graph hops")
    p.add_argument("--limit", type=int, default=500, help="raw gold hit cap")
    p.add_argument("--vector", action="store_true", help="enable e5 thread edges (off by default)")
    p.add_argument("--no-refresh", action="store_true", help="allow a cached thread payload")
    p.add_argument("--json", action="store_true", help="print structured JSON")
    return p


def _dump(payload: dict[str, Any]) -> None:
    for row in payload["rows"]:
        missing = ",".join(row["missing_events"]) or "-"
        print(
            f"arm={row['arm']} platform={row['platform']} "
            f"precision={row['precision']:.4f} recall={row['recall']:.4f} "
            f"f1={row['f1']:.4f} gold={row['gold']} predicted={row['predicted']} "
            f"shared={row['shared']} missing={len(row['missing'])} "
            f"missing_events={missing} bloat={len(row['bloat'])} "
            f"clips={row['clips']}"
        )


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(extract_db_option(list(sys.argv[1:] if argv is None else argv)))
    db = EXPLICIT_DB
    if not db:
        print("thread-eval: --db PATH is required (live H: archive only)", file=sys.stderr)
        return 2
    if not db_guard(Path(db)):
        return 3
    since, to = args.since, args.to
    if not since or not to:
        derived = window(args.days)
        since, to = since or derived[0], to or derived[1]
    try:
        payload = compare(
            args.query, db=db, channel=args.channel, platform=args.platform,
            days=args.days, since=since, to=to, window_sec=args.window,
            max_hops=args.hops, use_vector=args.vector, limit=args.limit,
            refresh=not args.no_refresh,
        )
    except RuntimeError as exc:
        print(f"thread-eval CANNOT-MEASURE: {exc}", file=sys.stderr)
        return 3
    except (OSError, sqlite3.Error) as exc:
        print(f"thread-eval CANNOT-MEASURE: archive read failed: {exc}", file=sys.stderr)
        return 3
    payload["since"], payload["to"] = since, to
    if args.json:
        print(json.dumps(payload, ensure_ascii=False, indent=2))
    else:
        _dump(payload)
    return 0 if any(r["arm"] == "thread" and r["predicted"] for r in payload["rows"]) else 1


if __name__ == "__main__":
    raise SystemExit(main())
