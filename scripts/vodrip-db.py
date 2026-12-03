"""Rebuild, export and pack the canonical VOD.RIP archive.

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
* pack-vod stores one VOD's video, chat, transcript and embedding rows in
  a Zstd-compressed SQLite snapshot. restore-vod checks the snapshot and
  restores it to a new SQLite path with its phrase indexes intact.
* Pack manifest v2 records canonical table columns and row counts; pack refuses
  source schemas that would silently default missing or extra fields, and
  restore validates the recorded schema/counts. Version-1 packs remain readable.
* This tool NEVER overwrites an existing archive and NEVER silently writes
  off the configured data root. Both refusals are typed (exit 3) and name
  the exact path. That guard is the permanent answer to the C: orphan: the
  live API fell back to C:\\VOD.RIP-data after H: was deleted, because
  settings.data_dir was empty again (measured 2026-11-30).

Exit codes: 0 success, 2 usage, 3 typed refusal, 4 verification failure.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import sqlite3
import sys
import tempfile
from contextlib import closing
from pathlib import Path
from typing import Any, Iterator, Sequence

# The CLI lives in scripts/; production modules live in backend/. Add that
# directory once so `services.archive_db.SCHEMA` is the SAME DDL the 51
# callers use, never a copy that can drift.
_BACKEND = Path(__file__).resolve().parent.parent / "backend"
if str(_BACKEND) not in sys.path:
    sys.path.insert(0, str(_BACKEND))

_GIB = 1024 ** 3
# No hardcoded H: default: the live resolver owns VODRIP_ARCHIVE_DB ->
# VODRIP_DATA_DIR -> settings -> fastest-drive/APPDATA precedence. A machine
# whose H: is gone still targets the archive the running app actually uses.

_MAX_EXPORT_ROWS = 200_000
_EXPORT_CHUNK = 5_000
_PACK_MAX_BYTES = 256 * 1024**2
_PACK_FILE = "archive.db.zst"
_EXPORT_COLUMNS = {
    "messages": ("platform", "video_id", "offset_sec", "text"),
    "transcripts": ("platform", "video_id", "start_sec", "text"),
}


def _live_db_path() -> Path:
    """The live archive path, from the SAME resolver the app boots with."""
    from services.archive_db import _db_path

    return Path(_db_path())


def _target_path(value: str | None) -> Path:
    return Path(value).expanduser() if value else _live_db_path()


def _default_cold() -> Path:
    return _live_db_path().parent / "cold"


def _data_roots() -> list[Path]:
    """Writable roots resolved from live config, never a stale H: path.

    ``_db_path()`` owns VODRIP_ARCHIVE_DB -> VODRIP_DATA_DIR -> settings ->
    fastest-drive/APPDATA precedence; its parent is the only root a rebuild
    may target by default. An explicit VODRIP_DATA_DIR stays a root for
    one-off exports; every other path needs --allow-path REASON.
    """
    roots: list[Path] = []
    env = os.environ.get("VODRIP_DATA_DIR")
    if env:
        roots.append(Path(env).resolve())
    roots.append(_live_db_path().parent.resolve())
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


def _sidecar_reason(target: Path) -> str | None:
    """Refuse a fresh main file beside stale SQLite WAL/SHM sidecars.

    Opening a new archive next to a killed writer's -wal/-shm would attach
    its frames to unrelated rows (or let SQLite replay them over the new
    file). Both paths and their sizes are named so the operator can move
    them aside deliberately; --allow-path does not bypass this guard.
    """
    wal = Path(str(target) + "-wal")
    shm = Path(str(target) + "-shm")
    if not wal.exists() and not shm.exists():
        return None
    wal_size = wal.stat().st_size if wal.exists() else 0
    shm_size = shm.stat().st_size if shm.exists() else 0
    return (
        f"stale SQLite sidecars beside '{target.resolve()}': "
        f"'{wal}' ({wal_size} bytes), '{shm}' ({shm_size} bytes); "
        "refusing to open a fresh main file beside them — move them aside explicitly"
    )


def _connect(path: Path) -> sqlite3.Connection:
    """Apply the SAME per-connection pragmas as services.archive_db._open_conn.

    SCHEMA is imported from the production module so the fresh DB has exactly
    the tables/triggers the 51 callers expect; duplicating the DDL here would
    drift the moment a migration lands.
    """
    from services.archive_db import SCHEMA, _ensure_lang_column, _migrate_fts_contentless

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

    # Live boot creates idx_transcripts_lang in _ensure_lang_column (SCHEMA
    # omits it so legacy tables without `lang` survive executescript). Phrase
    # search filters transcripts.lang, so a rebuilt archive needs the same
    # index as the 51 production callers.
    _ensure_lang_column(conn)

    conn.commit()
    return conn


def cmd_rebuild(args: argparse.Namespace) -> int:
    target = _target_path(args.target)
    sidecar = _sidecar_reason(target)
    if sidecar:
        print(f"VODRIP-DB REFUSED: {sidecar}", file=sys.stderr)
        return 3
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
        indexes = {
            r[0]
            for r in conn.execute("SELECT name FROM sqlite_master WHERE type='index'")
        }
        missing_idx = sorted({"idx_transcripts_video", "idx_transcripts_lang"} - indexes)
        if missing_idx:
            print(f"VODRIP-DB FAIL: missing indexes {missing_idx}", file=sys.stderr)
            return 4
        lang_cols = {r[1] for r in conn.execute("PRAGMA table_info(transcripts)")}
        if "lang" not in lang_cols:
            print("VODRIP-DB FAIL: transcripts.lang missing", file=sys.stderr)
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


def _rows(
    conn: sqlite3.Connection,
    table: str,
    *,
    platform: str | None = None,
    video_id: str | None = None,
) -> Iterator[tuple[Any, ...]]:
    where = ""
    params: tuple[str, ...] = ()
    if platform is not None and video_id is not None:
        # Both content tables have composite per-video indexes beginning with
        # (platform, video_id), so this remains a bounded index lookup.
        where = " WHERE platform = ? AND video_id = ?"
        params = (platform, video_id)
    if table == "messages":
        order = "offset_sec, rowid" if where else "rowid"
        sql = f"SELECT platform,video_id,offset_sec,text FROM messages{where} ORDER BY {order}"
    elif table == "transcripts":
        order = "start_sec, rowid" if where else "rowid"
        sql = f"SELECT platform,video_id,start_sec,text FROM transcripts{where} ORDER BY {order}"
    else:
        raise ValueError(table)
    cur = conn.execute(sql, params)
    while True:
        batch = cur.fetchmany(_EXPORT_CHUNK)
        if not batch:
            break
        for row in batch:
            yield tuple(row)


def cmd_cold_export(args: argparse.Namespace) -> int:
    platform = getattr(args, "platform", None)
    video_id = getattr(args, "video_id", None)
    if (platform is None) != (video_id is None):
        print("VODRIP-DB REFUSED: --platform and --video-id must be used together", file=sys.stderr)
        return 3
    if platform is not None and (not platform.strip() or not video_id.strip() or not args.out):
        print("VODRIP-DB REFUSED: selected export requires a platform, video ID and fresh --out", file=sys.stderr)
        return 3
    src = _target_path(args.db)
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
    dest_root = _default_cold() if not args.out else Path(args.out).expanduser()

    if not args.allow_path.strip() and not any(
        dest_root.resolve().is_relative_to(root) for root in _data_roots()
    ):
        print(
            f"VODRIP-DB REFUSED: cold export path '{dest_root}' off data root; "
            "pass --allow-path REASON",
            file=sys.stderr,
        )
        return 3
    try:
        # Reserve the selected export directory so concurrent calls cannot
        # replace each other's files and a full export cannot be mistaken for it.
        dest_root.mkdir(parents=True, exist_ok=platform is None)
    except FileExistsError:
        print(f"VODRIP-DB REFUSED: choose a fresh --out; {dest_root} exists", file=sys.stderr)
        return 3
    conn = sqlite3.connect(f"file:{src}?mode=ro", uri=True)
    total = 0
    created: list[Path] = []
    active_writer: Any = None

    def drop_partial() -> None:
        nonlocal active_writer
        if active_writer is not None:
            try:
                active_writer.close()
            except Exception:  # noqa: BLE001 - cleanup must not mask the refusal
                pass
            active_writer = None
        for path in created:
            try:
                path.unlink(missing_ok=True)
            except OSError:
                pass

    try:
        for table in ("messages", "transcripts"):
            writer: Any = None
            batch: list[tuple[Any, ...]] = []

            def flush(rows: list[tuple[Any, ...]]) -> None:
                nonlocal writer, active_writer
                if not rows:
                    return
                arr = pa.Table.from_pylist(
                    [
                        dict(zip(_EXPORT_COLUMNS[table], r))
                        for r in rows
                    ]
                )
                if writer is None:
                    path = dest_root / f"{table}.parquet"
                    writer = pq.ParquetWriter(
                        str(path),
                        arr.schema,
                        compression="zstd",
                        compression_level=3,
                    )
                    created.append(path)
                    active_writer = writer
                writer.write_table(arr)

            for row in _rows(conn, table, platform=platform, video_id=video_id):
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
                active_writer = None
    except Exception:
        drop_partial()
        raise
    finally:
        conn.close()
    if total > _MAX_EXPORT_ROWS:
        drop_partial()
        print(
            f"VODRIP-DB REFUSED: source exceeds declared {_MAX_EXPORT_ROWS} row "
            f"ceiling; removed partial cold export at {dest_root}",
            file=sys.stderr,
        )
        return 3
    sizes = {p.name: p.stat().st_size for p in dest_root.glob("*.parquet")}
    print(f"COLD-EXPORT {src} -> {dest_root}: rows={total} sizes={sizes}")
    return 0


def _copy_pack_bytes(source, target, limit: int) -> tuple[int, str]:
    digest = hashlib.sha256()
    size = 0
    while block := source.read(1024**2):
        size += len(block)
        if size > limit:
            raise ValueError(f"snapshot exceeds byte limit ({limit})")
        digest.update(block)
        target.write(block)
    return size, digest.hexdigest()


_PACK_TABLES = ("videos", "messages", "transcripts", "transcript_embeddings")


def _schema_digest(schema: dict[str, list[str]]) -> str:
    payload = json.dumps(schema, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(payload).hexdigest()


def _snapshot_vod(
    source: Path, target: Path, key: tuple[str, str]
) -> tuple[dict[str, int], dict[str, list[str]]]:
    filters = {
        "videos": "platform=? AND video_id=?",
        "messages": "platform=? AND video_id=?",
        "transcripts": "platform=? AND video_id=?",
        "transcript_embeddings": (
            "transcript_id IN (SELECT id FROM transcripts WHERE platform=? AND video_id=?)"
        ),
    }
    with closing(sqlite3.connect(source.resolve().as_uri() + "?mode=ro", uri=True)) as src, closing(_connect(target)) as dst:
        src.execute("BEGIN")
        dst.execute(f"PRAGMA max_page_count={_PACK_MAX_BYTES // 4096}")
        if not src.execute("SELECT 1 FROM videos WHERE platform=? AND video_id=?", key).fetchone():
            raise ValueError(f"VOD {key!r} is missing from the source")

        def columns(conn: sqlite3.Connection, table: str) -> list[str]:
            return [row[1] for row in conn.execute(f"PRAGMA table_info({table})")]

        counts = {}
        schema = {}
        with dst:
            for table, where in filters.items():
                fields = columns(src, table)
                target_fields = columns(dst, table)
                if not fields:
                    raise ValueError(f"unsupported source schema for {table}: table missing")
                if set(fields) != set(target_fields):
                    missing = sorted(set(target_fields) - set(fields))
                    extra = sorted(set(fields) - set(target_fields))
                    raise ValueError(
                        f"unsupported source schema for {table}: missing={missing}, extra={extra}; "
                        "migrate the source DB before packing"
                    )
                # Record the canonical snapshot's column order. A source database
                # with the same named columns in a different order is still safe
                # because inserts name every source column explicitly.
                schema[table] = target_fields
                names = ", ".join(f'"{name}"' for name in fields)
                placeholders = ", ".join("?" for _ in fields)
                rows = src.execute(
                    f"SELECT {names} FROM {table} WHERE {where} LIMIT ?",
                    (*key, _MAX_EXPORT_ROWS + 1),
                )
                count = 0
                while batch := rows.fetchmany(_EXPORT_CHUNK):
                    count += len(batch)
                    if count > _MAX_EXPORT_ROWS:
                        raise ValueError(f"{table} exceeds {_MAX_EXPORT_ROWS} rows for this VOD")
                    dst.executemany(f"INSERT INTO {table} ({names}) VALUES ({placeholders})", batch)
                counts[table] = count
        dst.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    return counts, schema


def cmd_pack_vod(args: argparse.Namespace) -> int:
    import pyarrow as pa

    src, out = _target_path(args.db), Path(args.out).expanduser().absolute()
    reason = _guard(src, args.allow_path, must_exist=True) or _guard(out, args.allow_path, must_exist=False)
    try:
        if reason:
            raise ValueError(reason)
        with tempfile.TemporaryDirectory(dir=out.parent) as directory:
            work = Path(directory)
            snapshot = work / "archive.db"
            pack = work / "pack"
            pack.mkdir()
            counts, schema = _snapshot_vod(src, snapshot, (args.platform, args.video_id))
            with snapshot.open("rb") as source, pa.output_stream(str(pack / _PACK_FILE), compression="zstd") as target:
                size, digest = _copy_pack_bytes(source, target, _PACK_MAX_BYTES)
            (pack / "manifest.json").write_text(
                json.dumps({"version": 2, "platform": args.platform, "video_id": args.video_id,
                            "bytes": size, "sha256": digest, "rows": counts,
                            "schema": schema, "schema_sha256": _schema_digest(schema)}),
                encoding="utf-8",
            )
            pack.rename(out)
    except (OSError, ValueError, sqlite3.Error) as exc:
        print(f"VODRIP-DB REFUSED: {exc}", file=sys.stderr)
        return 3
    print(f"PACK {out} rows={counts} raw_bytes={size} compressed_bytes={(out / _PACK_FILE).stat().st_size}")
    return 0


def cmd_restore_vod(args: argparse.Namespace) -> int:
    import pyarrow as pa

    pack, db = Path(args.pack).expanduser(), Path(args.db).expanduser().absolute()
    reason = (
        _guard(pack, args.allow_path, must_exist=True)
        or _guard(db, args.allow_path, must_exist=False)
        or _sidecar_reason(db)
    )
    try:
        if reason:
            raise ValueError(reason)
        with (pack / "manifest.json").open("rb") as file:
            manifest = json.loads(file.read(4097))
        if not isinstance(manifest, dict) or manifest.get("version") not in (1, 2):
            raise ValueError("unsupported pack manifest")
        size = manifest.get("bytes")
        if type(size) is not int or not 0 < size <= _PACK_MAX_BYTES:
            raise ValueError("invalid snapshot size")
        with tempfile.TemporaryDirectory(dir=db.parent) as directory:
            staged = Path(directory) / "archive.db"
            with pa.input_stream(str(pack / _PACK_FILE), compression="zstd") as source, staged.open("wb") as target:
                actual = _copy_pack_bytes(source, target, size)
            if actual != (size, manifest.get("sha256")):
                raise ValueError("snapshot size or SHA-256 mismatch")
            with closing(sqlite3.connect(staged.as_uri() + "?immutable=1", uri=True)) as conn:
                if conn.execute("PRAGMA quick_check(1)").fetchone() != ("ok",):
                    raise ValueError("snapshot failed SQLite quick_check")
                rows = manifest.get("rows")
                if not isinstance(rows, dict) or set(rows) != set(_PACK_TABLES):
                    raise ValueError("invalid pack row-count manifest")
                for table in _PACK_TABLES:
                    expected_rows = rows[table]
                    if type(expected_rows) is not int or expected_rows < 0:
                        raise ValueError(f"invalid {table} row count in pack manifest")
                    actual_rows = conn.execute(f'SELECT count(*) FROM "{table}"').fetchone()[0]
                    if actual_rows != expected_rows:
                        raise ValueError(
                            f"{table} row-count mismatch: manifest={expected_rows}, snapshot={actual_rows}"
                        )
                if manifest.get("version") == 2:
                    schema = manifest.get("schema")
                    if not isinstance(schema, dict) or set(schema) != set(_PACK_TABLES):
                        raise ValueError("invalid pack schema manifest")
                    actual_schema = {
                        table: [row[1] for row in conn.execute(f'PRAGMA table_info("{table}")')]
                        for table in _PACK_TABLES
                    }
                    if schema != actual_schema or manifest.get("schema_sha256") != _schema_digest(schema):
                        raise ValueError("snapshot schema does not match pack manifest")
            if reason := _sidecar_reason(db):
                raise ValueError(reason)
            os.link(staged, db)
    except (OSError, ValueError, sqlite3.Error) as exc:
        print(f"VODRIP-DB REFUSED: {exc}", file=sys.stderr)
        return 3
    print(f"RESTORE {db} bytes={size}")
    return 0


def cmd_verify(args: argparse.Namespace) -> int:
    src = _target_path(args.db)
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
    r.add_argument("--target", default=None, help="defaults to live archive_db._db_path()")
    r.set_defaults(fn=cmd_rebuild)
    c = sub.add_parser("cold-export")
    c.add_argument("--db", default=None, help="defaults to live archive_db._db_path()")
    c.add_argument("--out", default=None, help="defaults to <live data dir>/cold")
    c.add_argument("--platform", default=None, help="export only one platform/video pair")
    c.add_argument("--video-id", default=None, help="required with --platform for a selected export")

    c.set_defaults(fn=cmd_cold_export)
    pack = sub.add_parser("pack-vod")
    pack.add_argument("--db")
    pack.add_argument("--out", required=True)
    pack.add_argument("--platform", required=True)
    pack.add_argument("--video-id", required=True)
    pack.set_defaults(fn=cmd_pack_vod)
    restore = sub.add_parser("restore-vod")
    restore.add_argument("--pack", required=True)
    restore.add_argument("--db", required=True)
    restore.set_defaults(fn=cmd_restore_vod)
    v = sub.add_parser("verify")
    v.add_argument("--db", default=None, help="defaults to live archive_db._db_path()")
    args = p.parse_args(argv)
    return args.fn(args)


if __name__ == "__main__":
    raise SystemExit(main())
