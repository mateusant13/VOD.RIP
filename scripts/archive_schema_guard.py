"""The census instrument's schema guard, in one importable place.

WHY THIS EXISTS
---------------
Measured 2026-12-02: `scripts/archive-census.py --db
H:/VOD.RIP-data/research-index.db` died with a raw
`sqlite3.OperationalError: no such table: videos` at `archive-census.py:48`. That
file is a real DB with `chat_buckets` (867 rows), `index_meta` (10) and
`thread_nodes`/`thread_runs` (54/3) — the wrong ARCHITECTURE for this census, and
the caller learned only "videos is missing", not what the file actually is.

So the guard answers two things at the door, before any census query runs:

  * `missing_required_tables` names the tables the census NEEDS that this DB does
    not have — a wrong-schema DB is a missing measurement, so the caller refuses
    with the actual table list, never with a traceback;
  * `is_wal_or_shm_path` refuses a `-wal`/`-shm` path. Those are sidecars of a
    main file, not databases: opening one read-only gives
    `file is not a database` or, worse, the sidecar's own content paraphrased as
    a census. This box's live H: archive has exactly that shape (main file gone,
    127 MB `-wal` and 32 KB `-shm` left), which is how the raw error arrived.

One importable module, not a copy pasted into each census: a guard that lives in
one place cannot drift from the contract it enforces.
"""
from __future__ import annotations

import os
import sqlite3
from pathlib import Path

# The tables `archive-census.py` actually reads. `videos` and `transcripts` are the
# transcripts section; `archive_jobs` is the queue section.
REQUIRED_TABLES: tuple[str, ...] = ("videos", "transcripts", "archive_jobs")

#: Suffixes SQLite owns for a main DB file. A path ending in one of these is a
#: sidecar, never a database to open.
SIDECAR_SUFFIXES: tuple[str, ...] = ("-wal", "-shm")


def missing_required_tables(conn: sqlite3.Connection, required: tuple[str, ...] = REQUIRED_TABLES) -> tuple[str, ...]:
    """Which of `required` this DB does NOT have, in declared order.

    Returns () for a DB that has all of them, so the caller can proceed. A caller
    that treats () as "wrong schema" is the bug this prevents: an empty tuple is
    the green, and a non-empty one is the diagnosis.
    """
    have = {
        row[0]
        for row in conn.execute(
            "SELECT name FROM sqlite_master WHERE type IN ('table','view')"
        ).fetchall()
        if row and row[0]
    }
    return tuple(t for t in required if t not in have)


def tables_present(conn: sqlite3.Connection) -> list[str]:
    """The tables this DB really has, sorted — the actual list a refusal prints."""
    return sorted(
        row[0]
        for row in conn.execute(
            "SELECT name FROM sqlite_master WHERE type IN ('table','view')"
        ).fetchall()
        if row and row[0]
    )


def is_wal_or_shm_path(path: str | os.PathLike) -> bool:
    """True when `path` is a SQLite sidecar (`-wal` / `-shm`), not a database."""
    low = str(path).lower()
    return any(low.endswith(suffix) for suffix in SIDECAR_SUFFIXES)


def strip_sidecar_suffix(path: str | os.PathLike) -> str:
    """`archive.db-wal` -> `archive.db`, so a refusal can name the main file.

    Only the recognised suffixes are stripped; any other path comes back
    unchanged, so this can never invent a main-file name.
    """
    s = str(path)
    for suffix in SIDECAR_SUFFIXES:
        if s.lower().endswith(suffix):
            return s[: -len(suffix)]
    return s


def sidecar_paths(path: str | os.PathLike) -> list[Path]:
    """The sidecars that exist beside `path`, in a fixed order.

    Read-only: existsSync + stat, no open. A sidecar's size is the number the
    refusal reports, so a "the file is 127 MB" claim about a missing main file is
    never a guess.
    """
    base = Path(path)
    out: list[Path] = []
    for suffix in ("-wal", "-shm"):
        p = base.with_name(base.name + suffix)
        if p.exists():
            out.append(p)
    return out


def sidecar_bytes(path: str | os.PathLike) -> int | None:
    """Total bytes across the existing sidecars, or None when there are none.

    None means "no sidecar", which is not 0: 0 would claim the bytes are gone
    when nobody looked.
    """
    scs = sidecar_paths(path)
    if not scs:
        return None
    total = 0
    for p in scs:
        try:
            total += p.stat().st_size
        except OSError:
            # A sidecar that vanished mid-stat: the sum is then a lower bound and
            # the caller says so. Never silently zero.
            return total or None
    return total