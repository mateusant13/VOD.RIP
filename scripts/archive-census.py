"""Archive census: ONE command for "what is the archive doing", not a probe per question.

Why (measured 2026-11-09): the transcription audit needed coverage, the silent
class and the queue composition, and each question was answered with its own
sequential scan of the 12.18 GB ``archive.db`` — four scans in one hour, the
8.7 MB/s single-process io shape the watcher DM charges to this box. A census is
a subsystem question with several answers, so it gets one command with
subcommands and ``--json``.

Cost per run: ONE materialisation of the distinct (platform, video_id) pairs in
``transcripts`` plus three small aggregations. Seconds, read-only, no writes.

    py -3 scripts/archive-census.py                    # all sections, table
    py -3 scripts/archive-census.py --json             # same numbers as JSON
    py -3 scripts/archive-census.py transcripts        # coverage + silent class
    py -3 scripts/archive-census.py queue              # archive_jobs composition

Run it under the box's ceiling for anything heavier than this:
``PYTHONPATH=I:/!watcher py -3 -m watcher run --cpu 30 -- py -3 scripts/archive-census.py``
"""
from __future__ import annotations

import argparse
import json
import os
import sqlite3
import sys
import time

DB = os.environ.get("VODRIP_ARCHIVE_DB") or os.path.join(
    os.environ.get("VODRIP_DATA_DIR") or r"H:/VOD.RIP-data", "archive.db"
)

# A queued transcribe job is work only if its id can name a VOD. Live rows are
# placeholders (`<platform>-live-<...>`); archive_db.enqueue_job refuses them and
# park_live_placeholder_transcribe_jobs() clears the legacy ones.
LIVE_PREFIXES = ("twitch-live-%", "kick-live-%", "youtube-live-%")


def _connect(path: str) -> sqlite3.Connection:
    conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=30)
    conn.row_factory = sqlite3.Row
    return conn


def transcripts(conn: sqlite3.Connection) -> dict:
    """Coverage per platform, and the videos with no transcript AND no reason."""
    rows = conn.execute(
        """WITH have AS (SELECT platform, video_id FROM transcripts GROUP BY 1, 2)
           SELECT v.platform AS platform,
                  COUNT(*) AS videos,
                  COUNT(h.video_id) AS transcribed,
                  SUM(CASE WHEN v.captions_unavailable_at IS NOT NULL THEN 1 ELSE 0 END) AS parked_no_captions,
                  SUM(CASE WHEN v.transcript_kind = 'blocked' THEN 1 ELSE 0 END) AS blocked,
                  SUM(CASE WHEN h.video_id IS NULL
                            AND v.captions_unavailable_at IS NULL
                            AND COALESCE(v.transcript_kind, '') <> 'blocked'
                       THEN 1 ELSE 0 END) AS silent
           FROM videos v
           LEFT JOIN have h ON h.platform = v.platform AND h.video_id = v.video_id
           GROUP BY v.platform
           ORDER BY 2 DESC"""
    ).fetchall()
    segs = conn.execute(
        "SELECT COUNT(*) AS segments, COUNT(DISTINCT video_id) AS videos FROM transcripts"
    ).fetchone()
    table = []
    for r in rows:
        n = int(r["videos"] or 0)
        table.append({
            "platform": r["platform"],
            "videos": n,
            "transcribed": int(r["transcribed"] or 0),
            "pct": round(100.0 * int(r["transcribed"] or 0) / n, 1) if n else 0.0,
            "parked_no_captions": int(r["parked_no_captions"] or 0),
            "blocked": int(r["blocked"] or 0),
            "silent": int(r["silent"] or 0),
        })
    return {
        "segments": int(segs["segments"] or 0),
        "segment_videos": int(segs["videos"] or 0),
        "platforms": table,
        "silent_total": sum(t["silent"] for t in table),
    }


def queue(conn: sqlite3.Connection) -> dict:
    """The archive_jobs ledger, with the transcribe queue split by id shape."""
    rows = conn.execute(
        "SELECT kind, status, COUNT(*) AS n FROM archive_jobs GROUP BY 1, 2"
    ).fetchall()
    jobs = {}
    for r in rows:
        jobs.setdefault(r["kind"], {})[r["status"]] = int(r["n"])
    placeholders = " OR ".join("video_id LIKE ?" for _ in LIVE_PREFIXES)
    live_queued = conn.execute(
        f"SELECT COUNT(*) AS n FROM archive_jobs WHERE kind='transcribe' "
        f"AND status='queued' AND ({placeholders})",
        LIVE_PREFIXES,
    ).fetchone()["n"]
    oldest = conn.execute(
        "SELECT MIN(created_at) AS t FROM archive_jobs WHERE kind='transcribe' AND status='queued'"
    ).fetchone()["t"]
    return {
        "kinds": jobs,
        "transcribe_queued": int(jobs.get("transcribe", {}).get("queued", 0)),
        "transcribe_queued_live_placeholders": int(live_queued or 0),
        "transcribe_oldest_queued": oldest,
    }


def _print_transcripts(data: dict) -> None:
    print(f"transcripts: {data['segments']} segment rows over {data['segment_videos']} videos")
    print(f"{'platform':9} {'videos':>7} {'transcribed':>12} {'pct':>6} {'parked':>7} {'blocked':>8} {'silent':>7}")
    for t in data["platforms"]:
        print(f"{t['platform']:9} {t['videos']:7} {t['transcribed']:12} {t['pct']:5.1f}% "
              f"{t['parked_no_captions']:7} {t['blocked']:8} {t['silent']:7}")
    print(f"silent total (no transcript, no recorded reason): {data['silent_total']}")


def _print_queue(data: dict) -> None:
    for kind, statuses in sorted(data["kinds"].items()):
        pairs = "  ".join(f"{s}={n}" for s, n in sorted(statuses.items()))
        print(f"{kind:11} {pairs}")
    print(f"transcribe queued {data['transcribe_queued']} "
          f"(live placeholders among them: {data['transcribe_queued_live_placeholders']}), "
          f"oldest {data['transcribe_oldest_queued']}")


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("section", nargs="?", default="all", choices=["all", "transcripts", "queue"])
    ap.add_argument("--json", action="store_true", help="machine-readable, for receipts")
    ap.add_argument("--db", default=DB, help=f"archive.db path (default {DB})")
    args = ap.parse_args(argv)

    if not os.path.exists(args.db):
        print(f"archive census: no DB at {args.db}", file=sys.stderr)
        return 4
    # No module-level rebinding: every helper takes the connection, and the
    # path was already resolved above from VODRIP_ARCHIVE_DB / VODRIP_DATA_DIR.

    t0 = time.monotonic()
    conn = _connect(args.db)
    try:
        out = {}
        if args.section in ("all", "transcripts"):
            out["transcripts"] = transcripts(conn)
        if args.section in ("all", "queue"):
            out["queue"] = queue(conn)
    finally:
        conn.close()
    out["wall_s"] = round(time.monotonic() - t0, 2)
    out["db_bytes"] = os.path.getsize(DB)

    if args.json:
        print(json.dumps(out, indent=1, sort_keys=True))
        return 0
    if "transcripts" in out:
        _print_transcripts(out["transcripts"])
    if "queue" in out:
        _print_queue(out["queue"])
    print(f"wall {out['wall_s']}s over a {out['db_bytes'] / 1e9:.2f} GB archive")
    return 0


if __name__ == "__main__":
    sys.exit(main())
