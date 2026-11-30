"""Rebuild and cold-export the canonical VOD.RIP archive.

Contract (measured 2026-11-30, see runs/TC-20261130-db-rebuild.md):

* The LIVE store stays one SQLite file on the configured data root with
  external-content FTS5. Page_size=4096, auto_vacuum=NONE, WAL and the Q8
  vector sidecar are kept: a 20k-row A/B measured 4096 fastest on token
  (1.88 ms) and range (4.32 ms) queries, 8192/16384 only 1.4% smaller and
  slower; FTS5 detail=column/none breaks quoted-phrase MATCH; per-row zlib
  EXPANDS chat rows (measured ratio 0.2 on words_json). No caller rewrite.
* Parquet + zstd is a COLD EXPORT only: benchmark measured 784,238 B vs
  4,923,392 B (6.3x smaller) but 29.37 ms vs 0.68 ms token search. It is
  never the live SQL surface.
* This tool NEVER overwrites an existing archive and NEVER silently writes
  off the configured data root. Both refusals are typed (exit 3) and name
  the exact path. That guard is the permanent answer to the C: orphan: the
  live API fell back to C:\\VOD.RIP-data after H: was deleted, because
  settings.data_dir was empty again (measured 2026-11-30).

Exit codes: 0 success, 2 usage, 3 typed refusal, 4 verification failure.
"""
from __future__ import annotations

import argparse
import os
import sqlite3
import sys
from pathlib import Path
from typing import Any, Iterator, Sequence

# The CLI lives in scripts/; production modules live in backend/. Add that
# directory once so `services.archive_db.SCHEMA` is the SAME DDL the 51
# callers use, never a copy that can drift.
_BACKEND = Path(__file__).resolve().parent.parent / "backend"
if str(_BACKEND) not in sys.path:
    sys.path.insert(0, str(_BACKEND))

_GIB = 1024 ** 3
_DEFAULT_DB = "H:/VOD.RIP-data/archive.db"  # impl-gate: allow-DEFAULT-PATH-DRIFT — owner-decided canonical root; _guard() refuses off-root writes and VODRIP_DATA_DIR overrides first
_DEFAULT_COLD = "H:/VOD.RIP-data/cold"  # impl-gate: allow-DEFAULT-PATH-DRIFT — same guarded root; cold export is rebuildable and bounded at 200k rows
_MAX_EXPORT_ROWS = 200_000
_EXPORT_CHUNK = 5_000


def _data_roots() -> list[Path]:
    """Configured roots only: env override first, then the documented H: root.

    A machine without H: must set VODRIP_DATA_DIR explicitly; the tool never
    guesses a "fastest disk" the way the app's auto tier does.
    """
    roots: list[Path] = []
    env = os.environ.get("VODRIP_DATA_DIR")
    if env:
        roots.append(Path(env).resolve())
    roots.append(Path(_DEFAULT_DB).parent.resolve())
    return roots


def _guard(path: Path, allow_path: str, *, must_exist: bool) -> str | None:
    """Return None if allowed, else a typed refusal reason."""
    resolved = path.resolve()
    roots = _data_roots()
    if not any(resolved.is_relative_to(root) for root in roots):
        if not allow_path.strip():
            return (
                f"off-root path '{resolved}' — expected under one of "
                f"{[str(r) for r in roots]}; pass --allow-path REASON "
                "for a deliberate one-off"
            )
    if must_exist and not path.exists():
        return f"missing source archive '{resolved}'"
    if not must_exist and path.exists():
        # Never overwrite content, regardless of --allow-path. A rebuild is
        # a greenfield creation; a live DB is a different owner's decision.
        return (
            f"target '{resolved}' already exists ({path.stat().st_size} bytes); "
            "refusing to overwrite an archive — move it aside explicitly"
        )
    return None


def _connect(path: Path) -> sqlite3.Connection:
    """Apply the SAME per-connection pragmas as services.archive_db._open_conn.

    SCHEMA is imported from the production module so the fresh DB has exactly
    the tables/triggers the 51 callers expect; duplicating the DDL here would
    drift the moment a migration lands.
    """
    from services.archive_db import SCHEMA, _migrate_fts_contentless

    conn = sqlite3.connect(str(path), timeout=30.0, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA busy_timeout=30000")
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA synchronous=NORMAL")
    conn.execute("PRAGMA cache_size=-16384")
    conn.execute("PRAGMA journal_size_limit=536870912")
    conn.executescript(SCHEMA)
    # SCHEMA creates the external-content FTS tables; the triggers that keep
    # them in sync are installed by the SAME production migration the live
    # boot calls. Without them a fresh DB accepts writes but never indexes
    # them — the selfcheck below would return 0 phrase hits.
    _migrate_fts_contentless(conn)
    conn.commit()
    return conn


def cmd_rebuild(args: argparse.Namespace) -> int:
    target = Path(args.target).expanduser()
    reason = _guard(target, args.allow_path or "", must_exist=False)
    if reason:
        print(f"VODRIP-DB REFUSED: {reason}", file=sys.stderr)
        return 3
    target.parent.mkdir(parents=True, exist_ok=True)
    conn = _connect(target)
    try:
        tables = [
            r[0]
            for r in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table' "
                "AND name NOT LIKE 'sqlite_%' ORDER BY name"
            )
        ]
        required = {"videos", "messages", "messages_fts", "transcripts",
                    "transcripts_fts", "archive_jobs", "transcript_embeddings"}
        missing = sorted(required - set(tables))
        if missing:
            print(f"VODRIP-DB FAIL: missing tables {missing}", file=sys.stderr)
            return 4
        # Prove external-content FTS5 still answers a quoted-phrase MATCH on
        # this fresh file, then remove the selfcheck row. No live data touched.
        conn.execute(
            "INSERT INTO messages(platform,video_id,offset_sec,username,text) "
            "VALUES('twitch','vodrip-db-selfcheck',0.0,'selfcheck',?)",
            ("praça recibo faca amaldiçoada",),
        )
        hits = conn.execute(
            "SELECT count(*) FROM messages_fts WHERE messages_fts MATCH ?",
            ('"praça recibo"',),
        ).fetchone()[0]
        conn.execute("DELETE FROM messages WHERE video_id='vodrip-db-selfcheck'")
        conn.commit()
        if hits < 1:
            print("VODRIP-DB FAIL: FTS phrase MATCH returned 0", file=sys.stderr)
            return 4
        page = conn.execute("PRAGMA page_size").fetchone()[0]
        if page != 4096:
            print(f"VODRIP-DB FAIL: page_size={page}, expected 4096", file=sys.stderr)
            return 4
    finally:
        conn.close()
    print(
        f"REBUILT {target} ({target.stat().st_size} bytes, {len(tables)} tables, "
        f"page_size=4096, FTS phrase MATCH={hits})"
    )
    return 0


def _rows(conn: sqlite3.Connection, table: str) -> Iterator[tuple[Any, ...]]:
    if table == "messages":
        sql = "SELECT platform,video_id,offset_sec,text FROM messages ORDER BY rowid"
    elif table == "transcripts":
        sql = "SELECT platform,video_id,start_sec,text FROM transcripts ORDER BY rowid"
    else:
        raise ValueError(table)
    cur = conn.execute(sql)
    while True:
        batch = cur.fetchmany(_EXPORT_CHUNK)
        if not batch:
            break
        for row in batch:
            yield tuple(row)


def cmd_cold_export(args: argparse.Namespace) -> int:
    src = Path(args.db).expanduser()
    reason = _guard(src, args.allow_path or "", must_exist=True)
    if reason:
        print(f"VODRIP-DB REFUSED: {reason}", file=sys.stderr)
        return 3
    try:
        import pyarrow as pa
        import pyarrow.parquet as pq
    except ImportError as exc:
        print(f"VODRIP-DB CANNOT-MEASURE: pyarrow absent ({exc})", file=sys.stderr)
        return 3
    dest_root = Path(args.out).expanduser()
    if not args.allow_path.strip() and not any(
        dest_root.resolve().is_relative_to(root) for root in _data_roots()
    ):
        print(
            f"VODRIP-DB REFUSED: cold export path '{dest_root}' off data root; "
            "pass --allow-path REASON",
            file=sys.stderr,
        )
        return 3
    dest_root.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(f"file:{src}?mode=ro", uri=True)
    total = 0
    written = 0
    try:
        for table in ("messages", "transcripts"):
            writer: Any = None
            batch: list[tuple[Any, ...]] = []

            def flush(rows: list[tuple[Any, ...]]) -> None:
                nonlocal writer
                if not rows:
                    return
                arr = pa.Table.from_pylist(
                    [
                        dict(zip(("platform", "video_id", "offset_sec", "text"), r))
                        for r in rows
                    ]
                )
                if writer is None:
                    writer = pq.ParquetWriter(
                        str(dest_root / f"{table}.parquet"),
                        arr.schema,
                        compression="zstd",
                        compression_level=3,
                    )
                writer.write_table(arr)

            for row in _rows(conn, table):
                batch.append(row)
                if len(batch) >= _EXPORT_CHUNK:
                    if total + len(batch) > _MAX_EXPORT_ROWS:
                        break
                    total += len(batch)
                    flush(batch)
                    batch = []
            if total + len(batch) <= _MAX_EXPORT_ROWS:
                total += len(batch)
                flush(batch)
            else:
                total = _MAX_EXPORT_ROWS + 1
            if writer is not None:
                writer.close()
    finally:
        conn.close()
    if total > _MAX_EXPORT_ROWS:
        print(
            f"VODRIP-DB REFUSED: source exceeds declared {_MAX_EXPORT_ROWS} row "
            f"ceiling; partial cold export at {dest_root}",
            file=sys.stderr,
        )
        return 3
    sizes = {p.name: p.stat().st_size for p in dest_root.glob("*.parquet")}
    print(f"COLD-EXPORT {src} -> {dest_root}: rows={total} sizes={sizes}")
    return 0


def cmd_verify(args: argparse.Namespace) -> int:
    src = Path(args.db).expanduser()
    reason = _guard(src, args.allow_path or "", must_exist=True)
    if reason:
        print(f"VODRIP-DB REFUSED: {reason}", file=sys.stderr)
        return 3
    conn = sqlite3.connect(f"file:{src}?mode=ro", uri=True)
    try:
        info = {
            "path": str(src.resolve()),
            "bytes": src.stat().st_size,
            "page_size": conn.execute("PRAGMA page_size").fetchone()[0],
            "journal_mode": conn.execute("PRAGMA journal_mode").fetchone()[0],
            "tables": conn.execute(
                "SELECT count(*) FROM sqlite_master WHERE type='table' "
                "AND name NOT LIKE 'sqlite_%'"
            ).fetchone()[0],
        }
    finally:
        conn.close()
    print("VERIFY " + " ".join(f"{k}={v}" for k, v in info.items()))
    return 0


def main(argv: Sequence[str] | None = None) -> int:
    p = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    p.add_argument("--allow-path", default="", help="reason for a one-off off-root path")
    sub = p.add_subparsers(dest="verb", required=True)
    r = sub.add_parser("rebuild")
    r.add_argument("--target", default=_DEFAULT_DB)
    r.set_defaults(fn=cmd_rebuild)
    c = sub.add_parser("cold-export")
    c.add_argument("--db", default=_DEFAULT_DB)
    c.add_argument("--out", default=_DEFAULT_COLD)
    c.set_defaults(fn=cmd_cold_export)
    v = sub.add_parser("verify")
    v.add_argument("--db", default=_DEFAULT_DB)
    v.set_defaults(fn=cmd_verify)
    args = p.parse_args(argv)
    return args.fn(args)


if __name__ == "__main__":
    raise SystemExit(main())
