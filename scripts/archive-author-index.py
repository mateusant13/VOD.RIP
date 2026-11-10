"""Build the two author-lookup indexes the chat-author search needs.

WHY (measured 2026-11-10): `/api/archive/search?username=…` filters
`messages` with `replace(lower(username),'@','') = ?` (and the same over
`display_name`). `messages` carries NO index on either expression, so every
author query is a full scan of 25 660 331 rows on a 12.24 GB db — 3.9 s for an
author with 9 hits, 8.0 s for one with zero. `count(*)` alone on that table
measured 33.6 s cold, so the scan is the floor, not the join.

A functional index is the only thing that makes the predicate selective, and
SQLite picks it up in an ALREADY RUNNING process (the schema cache is shared),
so this tool fixes the serving API without a restart — which matters here,
because a restart costs the 1.65 GB model re-read and kills four live audio
pulls.

    py -3 scripts/archive-author-index.py --check     # present? size? no write
    py -3 scripts/archive-author-index.py             # build if missing
    py -3 scripts/archive-author-index.py --drop      # remove (undo)

The build holds the write lock for the duration. Run it when the transcribe
child is between rows, or accept that its next insert waits.
"""
from __future__ import annotations

import argparse
import os
import sqlite3
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "backend"))

INDEXES = {
    "idx_messages_author_handle": (
        "CREATE INDEX IF NOT EXISTS idx_messages_author_handle "
        "ON messages(replace(lower(username), '@', ''))"
    ),
    "idx_messages_author_display": (
        "CREATE INDEX IF NOT EXISTS idx_messages_author_display "
        "ON messages(replace(lower(display_name), '@', '')) "
        "WHERE display_name IS NOT NULL"
    ),
}


def db_path() -> str:
    """The serving db, resolved by the SAME helper the app uses.

    `disk_hygiene.data_dir()` is what `archive_db` itself resolves (settings
    data_dir, else the auto-picked data disk, else APPDATA) — guessing here
    is how the first run opened an empty APPDATA file."""
    from services.disk_hygiene import data_dir

    return str(Path(data_dir()) / "archive.db")


def existing(conn: sqlite3.Connection) -> dict[str, int | None]:
    """{name: rootpage} for the indexes this tool owns that exist."""
    rows = conn.execute(
        "SELECT name, rootpage FROM sqlite_master WHERE type='index' AND name IN (?, ?)",
        tuple(INDEXES),
    ).fetchall()
    return {r[0]: r[1] for r in rows}


def size_mb(conn: sqlite3.Connection, page_size: int) -> None:
    """Print per-index page counts (sum of pages an index owns)."""
    for name in INDEXES:
        try:
            pages = conn.execute(
                "SELECT count(*) FROM dbstat WHERE name = ?", (name,)
            ).fetchone()[0]
        except sqlite3.OperationalError:
            print(f"  {name}: size unavailable (dbstat not compiled in)")
            return
        print(f"  {name}: {pages * page_size / 1e6:.0f} MB")


def main() -> int:
    # FIRST statement: this tool reads the whole 12.24 GB db. Caged at launch,
    # never after the DM (scripts/lib/cage.py, owner correction 2026-11-10).
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    from lib.cage import ensure_caged  # noqa: PLC0415 - after sys.path fix

    ensure_caged()

    ap = argparse.ArgumentParser()
    ap.add_argument("--check", action="store_true", help="report, never write")
    ap.add_argument("--drop", action="store_true", help="remove the indexes")
    ap.add_argument("--db", default="", help="override the archive.db path")
    args = ap.parse_args()

    path = args.db or db_path()
    if not Path(path).exists():
        print(f"no db at {path}")
        return 2
    print(f"db {path} ({os.path.getsize(path) / 1e9:.2f} GB)")

    if args.drop:
        conn = sqlite3.connect(path, timeout=120)
        for name in INDEXES:
            t0 = time.time()
            conn.execute(f"DROP INDEX IF EXISTS {name}")
            print(f"dropped {name} in {time.time() - t0:.1f}s")
        conn.commit()
        conn.close()
        return 0

    if args.check:
        conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=60)
        have = existing(conn)
        page_size = conn.execute("PRAGMA page_size").fetchone()[0]
        for name, sql in INDEXES.items():
            print(f"  {name}: {'PRESENT' if name in have else 'MISSING'}")
        if have:
            size_mb(conn, page_size)
        t0 = time.time()
        n = conn.execute(
            "SELECT count(*) FROM messages WHERE replace(lower(username),'@','') = 'caedrel'"
        ).fetchone()[0]
        print(f"  probe author scan: {n} rows in {time.time() - t0:.2f}s")
        conn.close()
        return 0

    conn = sqlite3.connect(path, timeout=600, isolation_level=None)
    conn.execute("PRAGMA busy_timeout = 600000")
    have = existing(conn)
    missing = {n: s for n, s in INDEXES.items() if n not in have}
    if not missing:
        print("both indexes already present — nothing to do")
        conn.close()
        return 0
    rows = conn.execute("SELECT count(*) FROM messages").fetchone()[0]
    print(f"messages rows: {rows}; building {len(missing)} index(es)")
    for name, sql in missing.items():
        t0 = time.time()
        conn.execute(sql)
        print(f"  {name}: built in {time.time() - t0:.1f}s")
    conn.execute("ANALYZE messages")
    conn.close()

    conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=60)
    page_size = conn.execute("PRAGMA page_size").fetchone()[0]
    size_mb(conn, page_size)
    t0 = time.time()
    n = conn.execute(
        "SELECT count(*) FROM messages WHERE replace(lower(username),'@','') = 'caedrel'"
    ).fetchone()[0]
    print(f"  probe author scan after: {n} rows in {time.time() - t0:.3f}s")
    conn.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
