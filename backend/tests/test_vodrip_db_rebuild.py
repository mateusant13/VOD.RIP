"""Real-SQLite tests for scripts/vodrip-db.py (rebuild + cold export).

Contract: the fresh DB must keep the production schema and external-content
FTS5 phrase search; off-root and overwrite writes are typed refusals; the cold
Parquet/zstd export round-trips rows and refuses an unbounded walk.
"""
from __future__ import annotations

import importlib.util
import sqlite3
from pathlib import Path

import pytest

_CLI = Path(__file__).resolve().parents[2] / "scripts" / "vodrip-db.py"
_SPEC = importlib.util.spec_from_file_location("vodrip_db_cli", _CLI)
cli = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(cli)

_SCRATCH = Path("G:/Temp/vodrip-db-rebuild-tests")


@pytest.fixture()
def scratch(tmp_path: Path):
    root = _SCRATCH / tmp_path.name
    root.mkdir(parents=True, exist_ok=True)
    yield root
    for p in root.glob("**/*"):
        if p.is_file():
            p.unlink()
    for p in sorted(root.glob("**/*"), key=lambda x: len(x.parts), reverse=True):
        if p.is_dir():
            p.rmdir()
    try:
        root.rmdir()
    except OSError:
        pass


def _args(**kw):
    import argparse

    return argparse.Namespace(**kw)


@pytest.mark.parametrize("which", ["wal", "shm", "both"])
def test_rebuild_refuses_stale_wal_and_shm_sidecars(
    scratch: Path, capsys: pytest.CaptureFixture[str], which: str
):
    target = scratch / f"sidecar-{which}.db"
    wal = Path(str(target) + "-wal")
    shm = Path(str(target) + "-shm")
    payloads = {"wal": b"stale-wal-frames", "shm": b"sh"}
    if which in ("wal", "both"):
        wal.write_bytes(payloads["wal"])
    if which in ("shm", "both"):
        shm.write_bytes(payloads["shm"])
    rc = cli.cmd_rebuild(
        _args(target=str(target), allow_path="test: stale sidecars in scratch")
    )
    assert rc == 3
    err = capsys.readouterr().err
    assert str(wal) in err and str(shm) in err
    assert f"{wal.stat().st_size if wal.exists() else 0} bytes" in err
    assert f"{shm.stat().st_size if shm.exists() else 0} bytes" in err
    assert not target.exists()
    if wal.exists():
        assert wal.read_bytes() == payloads["wal"]
    if shm.exists():
        assert shm.read_bytes() == payloads["shm"]


def test_rebuild_creates_production_schema_and_phrase_search(scratch: Path):
    target = scratch / "fresh.db"
    rc = cli.cmd_rebuild(
        _args(target=str(target), allow_path="test: fresh rebuild in scratch")
    )
    assert rc == 0
    conn = sqlite3.connect(str(target))
    try:
        tables = {
            r[0]
            for r in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'"
            )
        }
        assert {"videos", "messages", "messages_fts", "transcripts",
                "transcripts_fts", "archive_jobs"} <= tables
        indexes = {
            r[0]
            for r in conn.execute("SELECT name FROM sqlite_master WHERE type='index'")
        }
        assert {"idx_transcripts_video", "idx_transcripts_lang"} <= indexes
        assert conn.execute("PRAGMA page_size").fetchone()[0] == 4096
        conn.execute(
            "INSERT INTO messages(platform,video_id,offset_sec,username,text) "
            "VALUES('twitch','v1',1.0,'tester','praça recibo faca amaldiçoada')"
        )
        conn.commit()
        hits = conn.execute(
            "SELECT count(*) FROM messages_fts WHERE messages_fts MATCH ?",
            ('"praça recibo"',),
        ).fetchone()[0]
    finally:
        conn.close()
    assert hits == 1


def test_rebuild_refuses_to_overwrite_existing_archive(scratch: Path):
    target = scratch / "existing.db"
    assert cli.cmd_rebuild(_args(target=str(target), allow_path="test")) == 0
    before = target.stat().st_size
    rc = cli.cmd_rebuild(_args(target=str(target), allow_path="test"))
    assert rc == 3
    assert target.stat().st_size == before


def test_rebuild_refuses_off_root_without_reason(tmp_path: Path):
    target = tmp_path / "offroot.db"
    rc = cli.cmd_rebuild(_args(target=str(target), allow_path=""))
    assert rc == 3
    assert not target.exists()


def test_cli_default_uses_live_resolver(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    target = tmp_path / "archive.db"
    monkeypatch.setenv("VODRIP_ARCHIVE_DB", str(target))
    from services.archive_db import invalidate_db_path_cache

    invalidate_db_path_cache()
    try:
        # The CLI's default no longer knows a hardcoded disk: it asks the same
        # resolver the app boots with, in the same process, for the same file.
        assert cli._live_db_path() == target
        assert cli._target_path(None) == target
        assert cli._default_cold() == tmp_path / "cold"
        assert cli._data_roots()[-1] == tmp_path.resolve()
    finally:
        invalidate_db_path_cache()


def test_cold_export_roundtrip_and_ceiling(
    scratch: Path, monkeypatch: pytest.MonkeyPatch
):

    src = scratch / "source.db"
    conn = sqlite3.connect(str(src))
    try:
        conn.executescript(
            """CREATE TABLE messages(platform TEXT,video_id TEXT,offset_sec REAL,text TEXT);
               CREATE TABLE transcripts(platform TEXT,video_id TEXT,start_sec REAL,text TEXT);"""
        )
        conn.executemany(
            "INSERT INTO messages VALUES(?,?,?,?)",
            [("twitch", "v", float(i), "praça recibo " * 8) for i in range(40)],
        )
        conn.executemany(
            "INSERT INTO transcripts VALUES(?,?,?,?)",
            [("twitch", "v", float(i), "desenho VIP miro " * 8) for i in range(40)],
        )
        conn.commit()
    finally:
        conn.close()
    out = scratch / "cold"
    rc = cli.cmd_cold_export(
        _args(db=str(src), out=str(out), allow_path="test: export in scratch")
    )
    assert rc == 0
    import pyarrow.parquet as pq

    table = pq.read_table(str(out / "messages.parquet"))
    assert table.num_rows == 40
    assert "praça recibo" in table.column("text")[0].as_py()
    transcripts = pq.read_table(str(out / "transcripts.parquet"))
    assert transcripts.column_names == ["platform", "video_id", "start_sec", "text"]
    assert transcripts.num_rows == 40
    assert transcripts.column("start_sec")[0].as_py() == 0.0
    assert "desenho VIP miro" in transcripts.column("text")[0].as_py()

    # Typed refusal before an unbounded walk: lower the declared ceiling.
    # Chunk=10 makes the FIRST table fit (40 rows) and the second write one
    # partial batch before the cap trips — the refusal must delete both
    # files this invocation created, and the partial transcripts batch must
    # still carry the production `start_sec` label.
    original_cap = cli._MAX_EXPORT_ROWS
    original_chunk = cli._EXPORT_CHUNK
    cli._MAX_EXPORT_ROWS = 50
    cli._EXPORT_CHUNK = 10
    seen: list = []
    real_write = pq.ParquetWriter.write_table

    def spy_write(self, table):
        seen.append(table)
        return real_write(self, table)

    monkeypatch.setattr(pq.ParquetWriter, "write_table", spy_write)
    small = scratch / "cold-cap"
    try:
        rc = cli.cmd_cold_export(
            _args(db=str(src), out=str(small), allow_path="test: cap arm")
        )
    finally:
        cli._MAX_EXPORT_ROWS = original_cap
        cli._EXPORT_CHUNK = original_chunk
    assert rc == 3
    assert not list(small.glob("*.parquet"))
    partial = [t for t in seen if {"start_sec", "offset_sec"} & set(t.column_names)]
    assert partial
    assert any(t.column_names == ["platform", "video_id", "start_sec", "text"]
               for t in partial)
    assert any(
        "start_sec" in t.column_names and t.column("start_sec")[0].as_py() == 0.0
        for t in partial
    )


def test_cold_export_can_select_one_indexed_video_without_overwriting(
    scratch: Path, capsys: pytest.CaptureFixture[str],
):
    src = scratch / "selected-source.db"
    conn = sqlite3.connect(str(src))
    try:
        conn.executescript(
            """CREATE TABLE messages(platform TEXT,video_id TEXT,offset_sec REAL,text TEXT);
               CREATE INDEX idx_messages_video ON messages(platform,video_id,offset_sec);
               CREATE TABLE transcripts(platform TEXT,video_id TEXT,start_sec REAL,text TEXT);
               CREATE INDEX idx_transcripts_video ON transcripts(platform,video_id,start_sec);"""
        )
        conn.executemany(
            "INSERT INTO messages VALUES(?,?,?,?)",
            [
                ("twitch", "cellbit-1", float(i), f"chat {i}") for i in range(3)
            ] + [("twitch", "other", 0.0, "not selected"), ("youtube", "cellbit-1", 0.0, "wrong platform")],
        )
        conn.executemany(
            "INSERT INTO transcripts VALUES(?,?,?,?)",
            [
                ("twitch", "cellbit-1", float(i), f"fala {i}") for i in range(4)
            ] + [("twitch", "other", 0.0, "not selected")],
        )
        for table, offset in (("messages", "offset_sec"), ("transcripts", "start_sec")):
            plan = " ".join(
                str(row[3]) for row in conn.execute(
                    f"EXPLAIN QUERY PLAN SELECT platform,video_id,{offset},text FROM {table} "
                    f"WHERE platform = ? AND video_id = ? ORDER BY {offset}, rowid",
                    ("twitch", "cellbit-1"),
                )
            )
            assert "SEARCH" in plan and "idx_" in plan and "TEMP B-TREE" not in plan
        conn.commit()
    finally:
        conn.close()

    out = scratch / "selected-cold"
    args = _args(
        db=str(src), out=str(out), allow_path="test: selected export in scratch",
        platform="twitch", video_id="cellbit-1",
    )
    assert cli.cmd_cold_export(args) == 0

    import pyarrow.parquet as pq

    messages_path = out / "messages.parquet"
    transcripts_path = out / "transcripts.parquet"
    messages = pq.read_table(str(messages_path))
    transcripts = pq.read_table(str(transcripts_path))
    assert messages.num_rows == 3
    assert transcripts.num_rows == 4
    assert set(messages.column("video_id").to_pylist()) == {"cellbit-1"}
    assert set(transcripts.column("video_id").to_pylist()) == {"cellbit-1"}
    assert all(value == "twitch" for value in messages.column("platform").to_pylist())
    assert all(value == "twitch" for value in transcripts.column("platform").to_pylist())
    assert pq.read_metadata(str(transcripts_path)).row_group(0).column(0).compression == "ZSTD"

    before = {path.name: path.read_bytes() for path in (messages_path, transcripts_path)}
    assert cli.cmd_cold_export(args) == 3
    capsys.readouterr()
    assert {path.name: path.read_bytes() for path in (messages_path, transcripts_path)} == before


def test_cold_export_requires_platform_and_video_id_pair(scratch: Path, capsys):
    src = scratch / "pair-source.db"
    sqlite3.connect(str(src)).close()
    rc = cli.cmd_cold_export(
        _args(db=str(src), out=str(scratch / "pair-out"), allow_path="test", platform="twitch")
    )
    assert rc == 3
    assert "must be used together" in capsys.readouterr().err


def test_verify_reports_typed_facts(scratch: Path):
    target = scratch / "verify.db"
    assert cli.cmd_rebuild(_args(target=str(target), allow_path="test")) == 0
    rc = cli.cmd_verify(_args(db=str(target), allow_path="test"))
    assert rc == 0
