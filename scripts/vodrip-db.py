"""Rebuild, export and pack the canonical VOD.RIP archive.

Contract (measured 2026-11-30, see runs/TC-20261130-db-rebuild.md):

* The LIVE store stays one SQLite file on the configured data root with
  external-content FTS5. Page_size=4096, auto_vacuum=NONE, WAL and the Q8
  vector sidecar are kept: a 20k-row A/B measured 4096 fastest on token
  (1.88 ms) and range (4.32 ms) queries, 8192/16384 only 1.4% smaller and
  slower; FTS5 detail=column/none breaks quoted-phrase MATCH. The measured
  per-row zlib ratio of 0.2 applies to transcript ``words_json`` only; chat
  and transcript ``text`` remain plain because the external-content FTS5
  indexes and their triggers consume those columns. ``compress-words`` stores
  profitable larger word arrays as versioned zlib payloads and migrates only
  values that shrink in bounded resumable batches. Small arrays stay plain
  JSON; receipts report signed byte deltas.
* Parquet + zstd is a COLD EXPORT only: benchmark measured 784,238 B vs
  4,923,392 B (6.3x smaller) but 29.37 ms vs 0.68 ms token search. It is
  never the live SQL surface.
* pack-vod stores one VOD's video, chat, transcript and embedding rows in
  a Zstd-compressed SQLite snapshot. restore-vod checks the snapshot and
  restores it to a new SQLite path with its phrase indexes intact.
* compress-words is an explicit bounded/resumable maintenance pass for
  profitable old transcript word arrays; it never runs during app startup.
* Pack manifest v3 records canonical table columns, row counts and requested-to-
  storage provenance for linked chat/transcript rows. Packs refuse source
  schemas that would silently default fields; restore validates schema, counts
  and linked row references. Version-1 and version-2 packs remain readable.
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
import time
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


_PACK_TABLES_V1_V2 = ("videos", "messages", "transcripts", "transcript_embeddings")
_PACK_TABLES = (*_PACK_TABLES_V1_V2, "video_aliases")
_TRANSCRIPT_PRIORITY = {"youtube": 0, "twitch": 1, "kick": 2}


def _version_words_payload(value: str | bytes | None) -> str:
    """Normalize legacy or current transcript words to the current encoding."""
    from services import archive_db

    return archive_db.encode_transcript_words(archive_db.decode_transcript_words(value))


def _normalize_staged_transcript_words(path: Path) -> None:
    """Normalize only the disposable pack/restore snapshot, never its source DB.

    Process one bounded payload at a time. The codec refuses payloads above its
    2 MiB decode ceiling; row ids and transactions make an interrupted stage
    harmless because callers discard the temporary directory on failure.
    """
    conn = sqlite3.connect(path)
    try:
        from services import archive_db

        columns = {row[1] for row in conn.execute('PRAGMA table_info("transcripts")')}
        if "words_json" not in columns:
            # Older pack schemas without word timings contain nothing to
            # normalize; the normal archive schema migration handles the field.
            return
        cursor = 0
        in_transaction = False
        pending_updates = 0
        while True:
            candidate = conn.execute(
                "SELECT id, CASE WHEN words_json IS NOT NULL THEN "
                "coalesce(length(substr(CAST(words_json AS BLOB), 1, ?)), 0) END AS payload_bytes "
                "FROM transcripts WHERE id > ? ORDER BY id LIMIT 1",
                (archive_db._WORDS_JSON_MAX_DECODE_BYTES + 1, cursor),
            ).fetchone()
            if candidate is None:
                break
            row_id = int(candidate[0])
            payload_bytes = candidate[1]
            if (
                payload_bytes is None
                or int(payload_bytes) > archive_db._WORDS_JSON_MAX_DECODE_BYTES
            ):
                raise ValueError(
                    f"transcript words payload exceeds the "
                    f"{archive_db._WORDS_JSON_MAX_DECODE_BYTES}-byte pack normalization limit "
                    f"at row {row_id}"
                )
            row = conn.execute(
                "SELECT words_json FROM transcripts WHERE id = ?", (row_id,)
            ).fetchone()
            if row is None:
                raise ValueError(f"transcript words row {row_id} disappeared while normalizing")
            stored = row[0]
            encoded = _version_words_payload(stored)
            if encoded != stored:
                if not in_transaction:
                    conn.execute("BEGIN")
                    in_transaction = True
                changed = conn.execute(
                    "UPDATE transcripts SET words_json = ? WHERE id = ? AND words_json IS ?",
                    (encoded, row_id, stored),
                )
                if changed.rowcount != 1:
                    raise ValueError(f"transcript words changed while normalizing row {row_id}")
                pending_updates += 1
            cursor = row_id
            if pending_updates >= 128 and in_transaction:
                conn.commit()
                in_transaction = False
                pending_updates = 0
        if in_transaction:
            conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def _schema_digest(schema: dict[str, list[str]]) -> str:
    payload = json.dumps(schema, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(payload).hexdigest()


def _pack_source_ids(
    src: sqlite3.Connection, key: tuple[str, str]
) -> dict[str, Any]:
    """Resolve the same chat/transcript storage rows as archive_db readers.

    These bounded indexed lookups mirror ``chat_row_id`` and
    ``transcript_source`` without rebinding archive_db's process-global
    connection away from the user's live archive. The requested row identity
    is always retained separately from the storage row in the manifest.
    """
    platform, video_id = key
    chat_source = key
    if not src.execute(
        "SELECT 1 FROM messages WHERE platform=? AND video_id=? LIMIT 1", key
    ).fetchone():
        chat_video = src.execute(
            """SELECT sibling.video_id
               FROM videos requested
               JOIN videos sibling ON sibling.platform=requested.platform
                 AND sibling.canonical_key=requested.canonical_key
               WHERE requested.platform=? AND requested.video_id=?
                 AND requested.canonical_key IS NOT NULL
                 AND sibling.video_id<>requested.video_id
                 AND EXISTS (SELECT 1 FROM messages m
                             WHERE m.platform=sibling.platform
                               AND m.video_id=sibling.video_id)
               ORDER BY (sibling.kind='live') DESC, sibling.duration_sec DESC
               LIMIT 1""",
            key,
        ).fetchone()
        if chat_video:
            chat_source = (platform, str(chat_video[0]))

    transcript_source: tuple[str, str] | None = None
    if src.execute(
        "SELECT 1 FROM transcripts WHERE platform=? AND video_id=? LIMIT 1", key
    ).fetchone():
        transcript_source = key
    elif platform in _TRANSCRIPT_PRIORITY:
        canonical = src.execute(
            """SELECT COALESCE(a.canonical_key, v.canonical_key)
               FROM videos v LEFT JOIN video_aliases a USING(platform, video_id)
               WHERE v.platform=? AND v.video_id=?""",
            key,
        ).fetchone()
        canonical_key = canonical[0] if canonical else None
        if canonical_key:
            members: dict[tuple[str, str], None] = {}
            # Keep both branches indexable, matching archive_db._group_members
            # and its alias-overrides-video rule.
            for row in src.execute(
                """SELECT v.platform, v.video_id FROM video_aliases a
                   JOIN videos v USING(platform, video_id)
                   WHERE a.canonical_key=?""",
                (canonical_key,),
            ):
                members[(str(row[0]), str(row[1]))] = None
            for row in src.execute(
                """SELECT v.platform, v.video_id FROM videos v
                   WHERE v.canonical_key=? AND NOT EXISTS (
                     SELECT 1 FROM video_aliases a
                     WHERE a.platform=v.platform AND a.video_id=v.video_id)""",
                (canonical_key,),
            ):
                members[(str(row[0]), str(row[1]))] = None
            candidates = sorted(
                (member for member in members if member[0] in _TRANSCRIPT_PRIORITY),
                key=lambda member: (_TRANSCRIPT_PRIORITY[member[0]], member[1]),
            )
            for candidate in candidates:
                if src.execute(
                    "SELECT 1 FROM transcripts WHERE platform=? AND video_id=? LIMIT 1",
                    candidate,
                ).fetchone():
                    transcript_source = candidate
                    break

    return {
        "requested": {"platform": platform, "video_id": video_id},
        "chat_storage": {"platform": chat_source[0], "video_id": chat_source[1]},
        "transcript_storage": (
            {"platform": transcript_source[0], "video_id": transcript_source[1]}
            if transcript_source else None
        ),
    }


def _snapshot_vod(
    source: Path, target: Path, key: tuple[str, str]
) -> tuple[dict[str, int], dict[str, list[str]], dict[str, Any]]:
    with closing(sqlite3.connect(source.resolve().as_uri() + "?mode=ro", uri=True)) as src, closing(_connect(target)) as dst:
        src.execute("BEGIN")
        dst.execute(f"PRAGMA max_page_count={_PACK_MAX_BYTES // 4096}")
        if not src.execute("SELECT 1 FROM videos WHERE platform=? AND video_id=?", key).fetchone():
            raise ValueError(f"VOD {key!r} is missing from the source")
        provenance = _pack_source_ids(src, key)
        linked = [
            (item["platform"], item["video_id"])
            for item in (provenance["chat_storage"], provenance["transcript_storage"])
            if item is not None
        ]
        video_keys = list(dict.fromkeys([key, *linked]))
        video_clause = "(platform,video_id) IN (" + ",".join("(?,?)" for _ in video_keys) + ")"
        video_params = tuple(part for pair in video_keys for part in pair)
        filters = {
            "videos": (video_clause, video_params),
            "video_aliases": (video_clause, video_params),
            "messages": ("platform=? AND video_id=?", tuple(provenance["chat_storage"].values())),
            "transcripts": (
                "platform=? AND video_id=?" if provenance["transcript_storage"] else "0",
                tuple(provenance["transcript_storage"].values()) if provenance["transcript_storage"] else (),
            ),
            "transcript_embeddings": (
                "transcript_id IN (SELECT id FROM transcripts WHERE platform=? AND video_id=?)"
                if provenance["transcript_storage"] else "0",
                tuple(provenance["transcript_storage"].values()) if provenance["transcript_storage"] else (),
            ),
        }

        def columns(conn: sqlite3.Connection, table: str) -> list[str]:
            return [row[1] for row in conn.execute(f"PRAGMA table_info({table})")]

        counts = {}
        schema = {}
        with dst:
            for table, (where, params) in filters.items():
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
                    (*params, _MAX_EXPORT_ROWS + 1),
                )
                count = 0
                while batch := rows.fetchmany(_EXPORT_CHUNK):
                    count += len(batch)
                    if count > _MAX_EXPORT_ROWS:
                        raise ValueError(f"{table} exceeds {_MAX_EXPORT_ROWS} rows for this VOD")
                    dst.executemany(f"INSERT INTO {table} ({names}) VALUES ({placeholders})", batch)
                counts[table] = count
        _normalize_staged_transcript_words(target)
        dst.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    return counts, schema, provenance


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
            counts, schema, provenance = _snapshot_vod(src, snapshot, (args.platform, args.video_id))
            with snapshot.open("rb") as source, pa.output_stream(str(pack / _PACK_FILE), compression="zstd") as target:
                size, digest = _copy_pack_bytes(source, target, _PACK_MAX_BYTES)
            (pack / "manifest.json").write_text(
                json.dumps({"version": 3, "platform": args.platform, "video_id": args.video_id,
                            "bytes": size, "sha256": digest, "rows": counts,
                            "schema": schema, "schema_sha256": _schema_digest(schema),
                            "provenance": provenance}),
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
        if not isinstance(manifest, dict) or manifest.get("version") not in (1, 2, 3):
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
                pack_tables = _PACK_TABLES if manifest.get("version") == 3 else _PACK_TABLES_V1_V2
                if not isinstance(rows, dict) or set(rows) != set(pack_tables):
                    raise ValueError("invalid pack row-count manifest")
                for table in pack_tables:
                    expected_rows = rows[table]
                    if type(expected_rows) is not int or expected_rows < 0:
                        raise ValueError(f"invalid {table} row count in pack manifest")
                    actual_rows = conn.execute(f'SELECT count(*) FROM "{table}"').fetchone()[0]
                    if actual_rows != expected_rows:
                        raise ValueError(
                            f"{table} row-count mismatch: manifest={expected_rows}, snapshot={actual_rows}"
                        )
                if manifest.get("version") in (2, 3):
                    schema = manifest.get("schema")
                    if not isinstance(schema, dict) or set(schema) != set(pack_tables):
                        raise ValueError("invalid pack schema manifest")
                    actual_schema = {
                        table: [row[1] for row in conn.execute(f'PRAGMA table_info("{table}")')]
                        for table in pack_tables
                    }
                    if schema != actual_schema or manifest.get("schema_sha256") != _schema_digest(schema):
                        raise ValueError("snapshot schema does not match pack manifest")
                if manifest.get("version") == 3:
                    provenance = manifest.get("provenance")
                    if not isinstance(provenance, dict) or not isinstance(provenance.get("requested"), dict):
                        raise ValueError("invalid linked-source provenance")
                    for source_field, table in (("chat_storage", "messages"), ("transcript_storage", "transcripts")):
                        source = provenance.get(source_field)
                        if source is None and source_field == "transcript_storage":
                            continue
                        if not isinstance(source, dict) or not all(
                            isinstance(source.get(field), str) and source[field]
                            for field in ("platform", "video_id")
                        ):
                            raise ValueError(f"invalid {source_field} provenance")
                        if conn.execute(
                            f'SELECT 1 FROM "{table}" WHERE platform=? AND video_id=? LIMIT 1',
                            (source["platform"], source["video_id"]),
                        ).fetchone() is None and rows[table] > 0:
                            raise ValueError(f"linked {source_field} rows do not match provenance")
                        if conn.execute(
                            'SELECT 1 FROM videos WHERE platform=? AND video_id=? LIMIT 1',
                            (source["platform"], source["video_id"]),
                        ).fetchone() is None:
                            raise ValueError(f"linked {source_field} video row is missing")
                    requested = provenance["requested"]
                    if not all(
                        isinstance(requested.get(field), str) and requested[field]
                        for field in ("platform", "video_id")
                    ) or conn.execute(
                        'SELECT 1 FROM videos WHERE platform=? AND video_id=? LIMIT 1',
                        (requested["platform"], requested["video_id"]),
                    ).fetchone() is None:
                        raise ValueError("requested VOD row is missing from snapshot")
                    dangling = {
                        "video_aliases": "SELECT 1 FROM video_aliases a LEFT JOIN videos v USING(platform,video_id) WHERE v.video_id IS NULL LIMIT 1",
                        "messages": "SELECT 1 FROM messages m LEFT JOIN videos v USING(platform,video_id) WHERE v.video_id IS NULL LIMIT 1",
                        "transcripts": "SELECT 1 FROM transcripts t LEFT JOIN videos v USING(platform,video_id) WHERE v.video_id IS NULL LIMIT 1",
                        "transcript_embeddings": "SELECT 1 FROM transcript_embeddings e LEFT JOIN transcripts t ON t.id=e.transcript_id WHERE t.id IS NULL LIMIT 1",
                    }
                    for table, sql in dangling.items():
                        if conn.execute(sql).fetchone() is not None:
                            raise ValueError(f"{table} contains a dangling linked row reference")
            _normalize_staged_transcript_words(staged)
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


def cmd_compress_words(args: argparse.Namespace) -> int:
    if not 1 <= args.max_batches <= 32:
        print("VODRIP-DB REFUSED: max-batches must be between 1 and 32", file=sys.stderr)
        return 2
    if not 0 <= args.pause_ms <= 1000:
        print("VODRIP-DB REFUSED: pause-ms must be between 0 and 1000", file=sys.stderr)
        return 2
    if not 0.1 <= args.max_seconds <= 30.0:
        print("VODRIP-DB REFUSED: max-seconds must be between 0.1 and 30", file=sys.stderr)
        return 2
    db = _target_path(args.db)
    reason = _guard(db, args.allow_path or "", must_exist=True)
    if reason:
        print(f"VODRIP-DB REFUSED: {reason}", file=sys.stderr)
        return 3
    os.environ["VODRIP_ARCHIVE_DB"] = str(db.resolve())
    from services import archive_db

    started = time.monotonic()
    deadline = started + float(args.max_seconds)
    batches = 0
    latest: dict[str, Any] = {"state": "pending"}
    try:
        while batches < args.max_batches and time.monotonic() < deadline:
            latest = archive_db.migrate_transcript_words_batch(
                row_limit=args.rows,
                byte_budget=args.bytes,
            )
            batches += 1
            if latest["state"] in ("complete", "blocked"):
                break
            if args.pause_ms:
                time.sleep(args.pause_ms / 1000.0)
    except (OSError, sqlite3.Error, ValueError) as exc:
        print(f"VODRIP-DB REFUSED: words migration failed: {exc}", file=sys.stderr)
        return 3
    finally:
        archive_db.close_connections()

    receipt = {
        "path": str(db.resolve()),
        "batches": batches,
        "elapsed_ms": round((time.monotonic() - started) * 1000),
        "batch_budget_expired": (
            latest.get("state") == "pending" and time.monotonic() >= deadline
        ),
        "batch_limit_reached": (
            latest.get("state") == "pending" and batches >= args.max_batches
        ),
        **latest,
    }
    print("WORDS-MIGRATION " + json.dumps(receipt, sort_keys=True))
    if latest.get("state") == "blocked":
        return 4
    if args.require_complete and latest.get("state") != "complete":
        return 4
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
    words = sub.add_parser(
        "compress-words",
        help="bounded, resumable transcript words_json compression pass",
    )
    words.add_argument("--db", default=None, help="defaults to live archive_db._db_path()")
    words.add_argument("--max-batches", type=int, default=1, help="at most 32 small batches per invocation")
    words.add_argument("--rows", type=int, default=128, help="rows per bounded batch (1..256)")
    words.add_argument("--bytes", type=int, default=512 * 1024, help="stored bytes per batch (1..1048576)")
    words.add_argument("--pause-ms", type=int, default=100, help="pause between batches (0..1000 ms)")
    words.add_argument(
        "--max-seconds", type=float, default=10.0,
        help="soft wall budget between batches; an active bounded batch always finishes",
    )
    words.add_argument("--require-complete", action="store_true", help="return 4 if this invocation leaves work pending")
    words.set_defaults(fn=cmd_compress_words)
    v = sub.add_parser("verify")
    v.add_argument("--db", default=None, help="defaults to live archive_db._db_path()")
    args = p.parse_args(argv)
    return args.fn(args)


if __name__ == "__main__":
    raise SystemExit(main())
