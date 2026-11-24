"""A WAL that outgrew its high-water mark must give the space back.

MEASURED 2026-11-01 on this box: `H:\\VOD.RIP-data\\archive.db-wal` was
**3.64 GB** while `PRAGMA wal_checkpoint(PASSIVE)` answered
`busy=0 log=766 checkpointed=766` — i.e. all data was already in the main
database and nothing was pinning the WAL. SQLite never shrinks the file after
a checkpoint (it resets the header and reuses), so the only reclaim is a
TRUNCATE checkpoint, and the app performed one only when the VACUUM path also
fired (freelist > 10%). Measured manually on that file: TRUNCATE is instant
when no reader pins it, H: went 35.0 -> 38.7 GB free.

The pass fixed here:
  * a WAL above the threshold is truncated and the bytes are returned,
  * a WAL below the threshold is left alone (no per-write churn),
  * a missing WAL is a no-op, not an error,
  * the app starts exactly one watcher thread (never one per open).
"""
from __future__ import annotations

import sqlite3
from pathlib import Path

from services import archive_db


def _make_db(tmp_path: Path, rows: int) -> Path:
    db = tmp_path / "archive.db"
    con = sqlite3.connect(db)
    con.execute("PRAGMA journal_mode=WAL")
    con.execute("CREATE TABLE t (id INTEGER PRIMARY KEY, blob TEXT)")
    con.commit()
    # Keep the connection OPEN so the -wal file exists while we test it.
    _KEEP.append(con)
    con.executemany("INSERT INTO t (blob) VALUES (?)", [("x" * 4096,) for _ in range(rows)])
    con.commit()
    return db


_KEEP: list[sqlite3.Connection] = []


def test_a_grown_wal_is_truncated_and_the_bytes_are_reported(tmp_path):
    db = _make_db(tmp_path, 400)
    wal = Path(str(db) + "-wal")
    before = wal.stat().st_size
    assert before > 64 * 1024, f"test needs a grown WAL, got {before} bytes"

    freed = archive_db.wal_hygiene_once(path=db, threshold=64 * 1024)

    assert freed > 0, "the pass must report what it reclaimed"
    assert wal.stat().st_size < before, "the file must actually shrink"
    assert freed <= before


def test_a_small_wal_is_left_alone(tmp_path):
    db = _make_db(tmp_path, 4)
    wal = Path(str(db) + "-wal")
    before = wal.stat().st_size if wal.exists() else 0

    assert archive_db.wal_hygiene_once(path=db, threshold=64 * 1024) == 0
    after = wal.stat().st_size if wal.exists() else 0
    assert after == before, "under the threshold nothing may be touched"


def test_a_missing_wal_is_not_an_error(tmp_path):
    db = tmp_path / "nope.db"
    assert archive_db.wal_hygiene_once(path=db, threshold=1) == 0


def test_the_watcher_thread_starts_exactly_once(monkeypatch):
    started = []

    class _FakeThread:
        def __init__(self, *args, **kwargs):
            name = kwargs.get("name")
            started.append(name)

        def start(self):
            pass

    monkeypatch.setattr(archive_db, "_wal_hygiene_started", False)
    monkeypatch.setattr(archive_db.threading, "Thread", _FakeThread)
    archive_db._ensure_wal_hygiene()
    archive_db._ensure_wal_hygiene()
    archive_db._ensure_wal_hygiene()
    assert started == ["wal-hygiene"], f"one watcher per process, got {started}"


def test_a_new_connection_caps_the_wal_it_grows(tmp_path):
    """`journal_size_limit` must be a BOUND, not -1.

    Measured 2026-11-10 (watcher dm-7de6682d9ef91cc91b80): `PRAGMA
    journal_size_limit` on the live DB answered -1, and a bulk ingest had grown
    the WAL to 15.7 GB with a 10.9 s TRUNCATE behind it. Nothing capped the file
    but wal_autocheckpoint's page trigger, so the peak was the pagefile's
    problem and a checkpoint that could not finish left readers on a 15.7 GB
    WAL. Every connection this module opens now carries the cap, so this arm
    reads it back off the connection the module itself builds.
    """
    db = _make_db(tmp_path, rows=4)
    con = archive_db._open_conn(db)
    try:
        assert con.execute("PRAGMA journal_size_limit").fetchone()[0] == 512 * 1024 * 1024
        assert con.execute("PRAGMA journal_mode").fetchone()[0].lower() == "wal"
    finally:
        con.close()


def test_an_unattended_vacuum_must_prove_it_can_pay_for_itself():
    """A full VACUUM writes a second copy of the WHOLE database.

    MEASURED 2026-11-24 on H:/VOD.RIP-data/archive.db: 17.23 GiB,
    `page_count 4 516 462 x 4096 B` == the file size, `freelist_count 0`,
    `auto_vacuum NONE`, WAL 247 MB. A VACUUM there copies ~18 GiB beside the
    original for zero reclaimable bytes. The three refusals below are the
    contract both boot paths now go through.
    """
    gib = 1024**3

    allowed, why = archive_db._vacuum_decision(
        freelist=0, file_bytes=18 * gib, free_bytes=122 * gib
    )
    assert allowed is False and "freelist is empty" in why, why

    allowed, why = archive_db._vacuum_decision(
        freelist=500_000, file_bytes=18 * gib, free_bytes=10 * gib
    )
    assert allowed is False and "needs" in why and "free" in why, why

    allowed, why = archive_db._vacuum_decision(
        freelist=500_000, file_bytes=18 * gib, free_bytes=122 * gib
    )
    assert allowed is False and "cap" in why, why

    allowed, why = archive_db._vacuum_decision(
        freelist=2000, file_bytes=200 * 1024**2, free_bytes=20 * gib
    )
    assert allowed is True, why


def test_the_env_cap_can_raise_the_ceiling_for_a_deliberate_run(monkeypatch):
    """An operator who means it can pay the write — the cap is a policy knob."""
    gib = 1024**3
    monkeypatch.setenv(archive_db.VACUUM_MAX_GB_ENV, "40")
    allowed, why = archive_db._vacuum_decision(
        freelist=500_000, file_bytes=18 * gib, free_bytes=122 * gib
    )
    assert allowed is True, why
