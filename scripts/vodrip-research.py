#!/usr/bin/env python3
"""vodrip-research — ask VOD.RIP's archive about live transcript AND chat.

The download CLI (vodrip-dl.py) moves media; this one answers questions about
what was said. It talks to the local archive directly, so the app does not
have to be running. Four verbs:

    index   build/resume chat vector buckets for a channel and date window
    search  hybrid answer: chat vectors + transcript vectors + FTS + events
    raw     independent substring scan of raw rows (no vectors, no FTS rank)
    eval    grade `search` against `raw` at 60 s granularity

Needs: 1 worker, 2 BLAS threads, <=40% of one machine's CPU, VeryLow IO.
Pin the thread vars BEFORE importing anything numeric — a hand-launched probe
does not inherit the app's arena cap, and an unpinned OpenBLAS reserves GBs.

Exit codes: 0 ok, 1 empty result, 2 usage/bad argument, 3 cannot measure.
"""
from __future__ import annotations

import os

# Import-order guard: same five variables archive_transcribe sets at import.
for _var in (
    "OMP_NUM_THREADS", "OPENBLAS_NUM_THREADS", "MKL_NUM_THREADS",
    "NUMEXPR_NUM_THREADS", "VECLIB_MAXIMUM_THREADS",
):
    os.environ.setdefault(_var, "2")

import argparse
import json
import sys
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "backend"))
_GIB = 1024 ** 3
_H_DATA_ROOT = Path("H:/VOD.RIP-data")


def _extract_db_option(argv: list[str]) -> list[str]:
    """Pull a global --db PATH out of argv and export it as VODRIP_ARCHIVE_DB.

    A manual pre-scan is used instead of an argparse parent because a parent
    shared by the root parser and the subparsers would have the subparser's
    default overwrite a --db that appeared before the verb. This accepts the
    flag in either position and leaves the rest of argv untouched.
    """
    rest: list[str] = []
    i = 0
    while i < len(argv):
        tok = argv[i]
        if tok == "--db":
            if i + 1 >= len(argv):
                print("vodrip-research: --db needs a PATH", file=sys.stderr)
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
            print("vodrip-research: --db needs a PATH", file=sys.stderr)
            raise SystemExit(2)
        os.environ["VODRIP_ARCHIVE_DB"] = value
    return rest


def _resolved_db() -> Path:
    """The exact path research.archive_path() will use for this probe."""
    override = os.environ.get("VODRIP_ARCHIVE_DB", "").strip()
    if override:
        return Path(override)
    try:
        from services import archive_db

        return Path(str(archive_db._db_path()))
    except Exception:
        return Path(os.environ.get("APPDATA", "")) / "VOD.RIP" / "archive.db"


def _db_guard() -> bool:
    """Refuse a probe that would silently read a small or off-root archive.

    Returns True only for the live, >=1 GiB archive under the H: data root.
    Anything else gets a loud stderr warning naming the exact path and size,
    and the verb is not run at all (exit 3, 'cannot measure'). This is the
    difference between warning about the C: orphan and actually using it.
    """
    path = _resolved_db()
    try:
        size = path.stat().st_size if path.exists() else 0
    except OSError:
        size = 0
    try:
        on_root = path.resolve().is_relative_to(_H_DATA_ROOT.resolve())
    except OSError:
        on_root = False
    if size >= _GIB and on_root:
        return True
    print(
        "VODRIP-RESEARCH DB GUARD WARNING: refusing silent use of archive DB "
        f"'{path}' (size={size} bytes, {size / _GIB:.3f} GiB); "
        f"expected >=1 GiB under {_H_DATA_ROOT}. "
        "Pass --db PATH or set VODRIP_ARCHIVE_DB to the live H: archive.",
        file=sys.stderr,
    )
    return False


def _dump(payload: dict[str, Any], args: argparse.Namespace) -> None:
    if args.json:
        print(json.dumps(payload, ensure_ascii=False, indent=2))
        return
    scope = payload.get("scope")
    if scope:
        family = ",".join(scope.get("channel_family") or []) or "-"
        searched = ",".join(scope.get("platforms_searched") or []) or "-"
        removed = scope.get("excluded") or []
        print(f"scope: channel={scope.get('channel')!r} family=[{family}] "
              f"searched=[{searched}] excluded={removed or 'none'} "
              f"archive={scope.get('archive')}")
        twin_scope = scope.get("twin_scope") or {}
        if twin_scope:
            print(f"twins: explicit={twin_scope.get('explicit')} "
                  f"excluded={twin_scope.get('excluded') or 'none'}")
    if args.command == "index":
        print(
            f"{payload['status']}: videos={payload.get('videos')} "
            f"done={payload.get('videos_done')} pending={payload.get('videos_pending')} "
            f"buckets={payload.get('buckets_written')} wall_s={payload.get('wall_s')}"
        )
        if payload.get("reason"):
            print(f"reason: {payload['reason']}")
        return
    if args.command == "eval":
        print(
            f"precision={payload['precision']} recall={payload['recall']} "
            f"f1={payload['f1']} tool={payload['tool_hits']} raw={payload['raw_hits']} "
            f"shared={payload['shared']}"
        )
        for h in payload["missed_by_tool"][:10]:
            print(f"  MISSED  {h['platform']}/{h['video_id']} @{h['start_sec']:.0f}s "
                  f"rank={h['tool_rank']} :: {h['snippet'][:120]}")
        for h in payload["tool_only"][:10]:
            print(f"  TOOL-ONLY {h['platform']}/{h['video_id']} @{h['start_sec']:.0f}s "
                  f"[{','.join(h['signals'])}] :: {h['snippet'][:120]}")
        return
    if args.command == "thread":
        stats = payload.get("stats") or {}
        print(
            f"{payload.get('status')} events={len(payload.get('events') or [])} "
            f"anchors={stats.get('anchors')} nodes={stats.get('nodes')} "
            f"walked={stats.get('walked')} clip_hints={stats.get('clip_hints')} "
            f"cache={stats.get('cache')} twins={stats.get('twins_injected', 0)} "
            f"wall_s={payload.get('wall_s')}"
        )
        for e in (payload.get("events") or [])[:8]:
            secs = f"{int(e['start_sec']) // 60:02d}:{int(e['start_sec']) % 60:02d}"
            print(f"  {e['platform']}/{e['video_id']} @{secs} "
                  f"score={e['score']:.3f} sources={','.join(e['sources'])} "
                  f"clip={e['clip']} :: {(e['snippets'] or [''])[0][:140]}")
        return
    if args.command == "raw":
        print(f"raw hits={len(payload['hits'])} terms={payload['terms']} "
              f"videos={payload.get('videos')} wall_s={payload['wall_s']}")
    else:
        print(
            f"hits={len(payload['hits'])} events={len(payload['events'])} "
            f"omitted_events={payload.get('omitted_events', 0)} "
            f"signals={payload['signals']} wall_s={payload['wall_s']}"
        )
    for h in payload["hits"][: args.limit]:
        secs = f"{int(h['start_sec']) // 60:02d}:{int(h['start_sec']) % 60:02d}"
        sig = ",".join(h.get("signals") or [h.get("kind", "")])
        print(f"  {h['platform']}/{h['video_id']} @{secs} [{sig}] "
              f"{h['score']:.3f} :: {h['snippet'][:160].replace(chr(10), ' ')}")
    omitted_events = max(0, len(payload.get("events", [])) - 5)
    for e in payload.get("events", [])[:5]:
        print(f"  EVENT {e['platform']}/{e['video_id']} {e['started_at']} "
              f"{e['start_sec']:.0f}-{e['end_sec']:.0f}s "
              f"({e['hit_count']} hits) {e['title'][:70]}")
    if omitted_events:
        print(f"  omitted_events={omitted_events}")


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="vodrip-research")
    p.add_argument(
        "--db", metavar="PATH",
        help="archive DB path; sets VODRIP_ARCHIVE_DB (accepted before or after the verb)",
    )
    sub = p.add_subparsers(dest="command", required=True)

    def common(sp: argparse.ArgumentParser) -> None:
        sp.add_argument("--channel", help="channel slug, e.g. cellbit / cellbitlives")
        sp.add_argument("--only-platform", dest="only_platform",
                        help="force ONE platform (twitch/kick/youtube); default: all + twin VODs")
        sp.add_argument("--since", help="YYYY-MM-DD inclusive (started_at)")
        sp.add_argument("--to", help="YYYY-MM-DD inclusive (started_at)")
        sp.add_argument("--json", action="store_true", help="print raw JSON")

    idx = sub.add_parser("index", help="build/resume chat vector buckets")
    common(idx)
    idx.add_argument("--budget", type=float, default=60.0, help="wall seconds for this pass")
    idx.add_argument("--max-buckets", type=int, default=4000)

    for name, help_text in (
        ("search", "hybrid transcript+chat research answer"),
        ("raw", "independent raw substring scan (no vectors/FTS rank)"),
        ("eval", "grade search against raw"),
    ):
        sp = sub.add_parser(name, help=help_text)
        sp.add_argument("query")
        common(sp)
        sp.add_argument("--limit", type=int, default=20)
        if name == "search":
            sp.add_argument("--mode", choices=("hybrid", "chat_only"), default="hybrid")
    th = sub.add_parser("thread", help="reconstruct a bounded narrative thread across platforms")
    th.add_argument("query")
    common(th)
    th.add_argument("--days", type=float, default=7.0, help="lookback window in days")
    th.add_argument("--window", type=float, default=1800.0, help="wall-clock seconds around each anchor")
    th.add_argument("--hops", type=int, default=12, help="max graph hops")
    th.add_argument("--no-vector", action="store_true", help="disable e5 edge signal")
    th.add_argument("--refresh", action="store_true", help="ignore the sidecar cache")
    return p


def main(argv: list[str] | None = None) -> int:
    raw_argv = list(sys.argv[1:] if argv is None else argv)
    args = build_parser().parse_args(_extract_db_option(raw_argv))
    if not _db_guard():
        return 3
    from services import research

    filters = {
        "platform": getattr(args, "only_platform", None), "channel": args.channel,
        "date_from": args.since, "date_to": args.to,
    }
    if args.command == "index":
        from services import chat_embed

        payload = chat_embed.backfill(
            research.archive_path(),
            chat_embed.default_index_path(),
            budget_s=args.budget, max_buckets=args.max_buckets,
            channel=args.channel, date_from=args.since, date_to=args.to,
            on_progress=lambda p: print(
                f"  {p['platform']}/{p['video_id']} id<={p['last_id']} "
                f"buckets={p['buckets']}", file=sys.stderr
            ) if not args.json else None,
        )
        _dump(payload, args)
        return 0 if payload.get("status") in ("OK", "PARTIAL", "EMPTY") else 3
    if args.command == "search":
        payload = research.research(args.query, limit=args.limit, mode=args.mode, **filters)
    elif args.command == "raw":
        payload = research.raw_hits(args.query, limit=args.limit, **filters)
    elif args.command == "thread":
        if args.days and not filters.get("date_from"):
            from datetime import date, timedelta
            filters = dict(filters)
            filters["date_from"] = (date.today() - timedelta(days=int(args.days))).isoformat()
        payload = research.thread(
            args.query, window_sec=args.window, max_hops=args.hops,
            use_vector=not args.no_vector, refresh=args.refresh, **filters,
        )
    else:
        payload = research.evaluate(args.query, limit=args.limit, **filters)
    _dump(payload, args)
    if args.command == "thread":
        return 0 if payload.get("events") else 1
    has = bool(payload.get("hits")) if args.command in ("search", "raw") else bool(payload.get("raw_hits"))
    return 0 if has else 1


if __name__ == "__main__":
    raise SystemExit(main())
