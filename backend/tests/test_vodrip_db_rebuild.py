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


def test_cold_export_roundtrip_and_ceiling(scratch: Path):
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
    # Typed refusal before an unbounded walk: lower the declared ceiling.
    original = cli._MAX_EXPORT_ROWS
    cli._MAX_EXPORT_ROWS = 10
    try:
        small = scratch / "cold-cap"
        rc = cli.cmd_cold_export(
            _args(db=str(src), out=str(small), allow_path="test: cap arm")
        )
        assert rc == 3
    finally:
        cli._MAX_EXPORT_ROWS = original


def test_verify_reports_typed_facts(scratch: Path):
    target = scratch / "verify.db"
    assert cli.cmd_rebuild(_args(target=str(target), allow_path="test")) == 0
    rc = cli.cmd_verify(_args(db=str(target), allow_path="test"))
    assert rc == 0
