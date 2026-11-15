"""Delete duplicated transcript rows from a COPY of an archive DB.

Duplicate key: (platform, video_id, round(start_sec, 3)) — the same cue
stored more than once. Measured 2026-11-09 on the live archive: 1 142 283 of
5 829 596 rows (19.6 %) sat in such groups. The writers that produced them are
fixed (one caption track per video + `insert_transcript`'s position guard); this
tool is the one-time cleanup for an EXISTING file.

SAFETY: this never runs against the live archive by default.

    # 1. operate on a copy, keep the original untouched
    cp "H:/VOD.RIP-data/archive.db" /tmp/archive-copy.db
    py -3 backend/scripts/dedupe_transcripts.py --db /tmp/archive-copy.db
    # -> prints the row count it WOULD delete and five examples; deletes nothing

    py -3 backend/scripts/dedupe_transcripts.py --db /tmp/archive-copy.db --apply

Keeper: the lowest id in each group (the first row written). Deletes ride the
transcripts FTS/embedding triggers, so the search index stays consistent.
"""
from __future__ import annotations

import argparse
import sqlite3
import sys

DUP_ROWS_SQL = """
SELECT id FROM (
    SELECT id,
           ROW_NUMBER() OVER (
               PARTITION BY platform, video_id, round(start_sec, 3)
               ORDER BY id
           ) AS rn
    FROM transcripts
)
WHERE rn > 1
"""


def find_duplicates(conn: sqlite3.Connection) -> list[int]:
    return [r[0] for r in conn.execute(DUP_ROWS_SQL)]


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--db", required=True, help="path to the archive DB COPY")
    ap.add_argument("--apply", action="store_true", help="actually delete (default: dry run)")
    args = ap.parse_args(argv)

    conn = sqlite3.connect(args.db)
    total = conn.execute("SELECT COUNT(*) FROM transcripts").fetchone()[0]
    dup_ids = find_duplicates(conn)
    print(f"db: {args.db}")
    print(f"transcripts: {total} rows, {len(dup_ids)} duplicated ({(len(dup_ids) / total * 100) if total else 0:.1f} %)")
    if not dup_ids:
        print("nothing to do")
        return 0

    marks = ",".join("?" * min(len(dup_ids), 5))
    sample = conn.execute(
        f"SELECT id, platform, video_id, seg_idx, start_sec, lang, substr(text, 1, 60) "
        f"FROM transcripts WHERE id IN ({marks}) ORDER BY id",
        dup_ids[:5],
    ).fetchall()
    print("first duplicates that would be deleted (id, platform, video_id, seg_idx, start_sec, lang, text):")
    for row in sample:
        print("   ", row)

    if not args.apply:
        print("DRY RUN — pass --apply to delete.")
        return 0

    conn.execute("CREATE TEMP TABLE _dup_ids(id INTEGER PRIMARY KEY)")
    conn.executemany("INSERT INTO _dup_ids(id) VALUES (?)", ((i,) for i in dup_ids))
    with conn:
        cur = conn.execute("DELETE FROM transcripts WHERE id IN (SELECT id FROM _dup_ids)")
        deleted = cur.rowcount
    left = conn.execute("SELECT COUNT(*) FROM transcripts").fetchone()[0]
    print(f"deleted {deleted} rows; transcripts now {left}")
    remaining = find_duplicates(conn)
    print(f"duplicate rows remaining: {len(remaining)}")
    return 0 if not remaining else 1


if __name__ == "__main__":
    sys.exit(main())
