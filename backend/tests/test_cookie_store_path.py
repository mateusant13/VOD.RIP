"""The cookie store must not be named `archive.db`.

Measured on this box 2026-10-28: `%APPDATA%\\VOD.RIP\\archive.db` was 24 KB with
ONE table (`session_cookies`) and no `videos`/`transcripts`. `cookie_store._db_path()`
defaulted to that filename, so the cookie store sat on the exact path every other
reader - `backend/tests/test_preview_panel.py`, archive_db's migration chain,
AGENTS.md - calls the video archive. `test_preview_panel.py` died at COLLECTION with
`no such table: transcripts` because that is what it found there.

The live app is fine (the archive resolves through `disk_hygiene.data_dir()` -> H:),
which is exactly why this is dangerous: nothing failed loudly. A path that lies is
worse than a path that is missing.

These tests pin the new name, keep the env override authoritative, and pin the three
migration rules that protect the owner's data: only a cookie store is copied, the
legacy file is never touched, and sqlite's backup API is used (the source is WAL).
"""

import os
import sqlite3
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from services import cookie_store as CS  # noqa: E402


@pytest.fixture()
def appdata(tmp_path, monkeypatch):
    """Point the store's app-data dir at a scratch dir; drop any env override."""
    monkeypatch.delenv("VODRIP_COOKIE_DB", raising=False)
    monkeypatch.setattr(CS, "_get_appdata_dir", lambda: tmp_path)
    monkeypatch.setattr(CS, "_conn", None)
    monkeypatch.setattr(CS, "_schema_ready", False)
    yield tmp_path
    CS.close_connections()


def _make_cookie_db(path: Path) -> None:
    con = sqlite3.connect(str(path))
    try:
        con.executescript(CS.SCHEMA)
        con.execute(
            "INSERT INTO session_cookies (platform, name, domain, path, secure, "
            "http_only, value_enc, expires, updated_at) "
            "VALUES ('youtube','SID','.youtube.com','/',1,1,'enc',NULL,'2026-10-28T00:00:00Z')"
        )
        con.commit()
    finally:
        con.close()


def _make_archive_db(path: Path) -> None:
    """A real archive - and one that ALSO carries a session_cookies table.

    The cookie table is deliberately present: without it this fixture would pass
    for the wrong reason, because the migration's first condition
    (`session_cookies` missing -> refuse) would already be true. This file is the
    only one the `videos` guard can save, so it has to look like the dangerous
    case: a database that has cookies AND the owner's videos.
    """
    con = sqlite3.connect(str(path))
    try:
        con.executescript(CS.SCHEMA)
        con.execute("CREATE TABLE videos (video_id TEXT PRIMARY KEY, platform TEXT)")
        con.execute("INSERT INTO videos VALUES ('abc','youtube')")
        con.commit()
    finally:
        con.close()


def test_the_default_is_not_named_archive(appdata):
    path = CS._db_path()
    assert path.name == CS.COOKIE_DB_NAME != CS.LEGACY_COOKIE_DB_NAME
    assert path.parent == appdata


def test_the_env_override_still_wins(appdata, monkeypatch, tmp_path):
    explicit = tmp_path / "elsewhere" / "my-cookies.db"
    monkeypatch.setenv("VODRIP_COOKIE_DB", str(explicit))
    assert CS._db_path() == explicit


def test_a_legacy_cookie_store_is_migrated_and_the_legacy_file_survives(appdata):
    legacy = appdata / CS.LEGACY_COOKIE_DB_NAME
    _make_cookie_db(legacy)

    assert CS.migrate_legacy_cookie_db(CS._db_path()) is True

    new = appdata / CS.COOKIE_DB_NAME
    assert new.is_file()
    con = sqlite3.connect(f"file:{new}?mode=ro", uri=True)
    try:
        rows = con.execute(
            "SELECT platform, name, value_enc FROM session_cookies"
        ).fetchall()
    finally:
        con.close()
    assert rows == [("youtube", "SID", "enc")]
    # The owner's old file is NOT ours to move or delete.
    assert legacy.is_file(), "a migration must never delete its source"


def test_a_real_archive_at_that_path_is_never_copied(appdata):
    legacy = appdata / CS.LEGACY_COOKIE_DB_NAME
    _make_archive_db(legacy)
    before = legacy.read_bytes()

    assert CS.migrate_legacy_cookie_db(CS._db_path()) is False

    assert not (appdata / CS.COOKIE_DB_NAME).exists()
    assert legacy.read_bytes() == before, "the archive must be byte-identical"
    # …and it really was the dangerous shape: cookies present, videos present.
    tables = CS._tables(legacy)
    assert "session_cookies" in tables and "videos" in tables


def test_a_file_too_big_to_be_a_cookie_store_is_refused_without_copying(appdata, monkeypatch):
    """The copy is bounded: the bound must refuse BEFORE any byte is copied.

    Without this, the size guard could be deleted and every other test would
    still pass (it did: reverting the bound left 9/9 green) - and the first
    thing the unguarded probe would do on a real machine is copy the ~10 GB
    archive into the temp dir at startup.
    """
    legacy = appdata / CS.LEGACY_COOKIE_DB_NAME
    with open(legacy, "wb") as fh:                       # sparse, costs no disk
        fh.truncate(CS._LEGACY_PROBE_MAX_BYTES + 1)

    # RECORD, do not raise: the probe wraps its copy in `except Exception`
    # (a probe must never break startup), so a raised AssertionError would be
    # swallowed and the test would pass while the copy happened.
    copies: list = []
    monkeypatch.setattr(CS.shutil, "copy2", lambda *a, **k: copies.append(a[0]))
    assert CS.migrate_legacy_cookie_db(CS._db_path()) is False
    assert copies == [], f"the probe copied a file it should have refused: {copies}"
    assert not (appdata / CS.COOKIE_DB_NAME).exists()


def test_a_transient_copy_failure_is_retried_rather_than_stranding_the_cookies(appdata, monkeypatch):
    """Windows answers a concurrent open with a sharing violation, not a tear.

    A single failed copy would leave the cookies in the legacy file until the
    next `get_conn` - and on the one run that could have migrated them. One
    retry is the fix; this proves the retry is what makes it succeed.
    """
    legacy = appdata / CS.LEGACY_COOKIE_DB_NAME
    _make_cookie_db(legacy)

    real_copy = CS.shutil.copy2
    calls: list = []

    def flaky(src, dst, *a, **k):
        calls.append(src)
        if len(calls) == 1:
            raise PermissionError(13, "sharing violation")
        return real_copy(src, dst, *a, **k)

    monkeypatch.setattr(CS.shutil, "copy2", flaky)
    assert CS.migrate_legacy_cookie_db(CS._db_path()) is True
    assert len(calls) == 2, f"expected one retry, saw {len(calls)} attempts"
    assert (appdata / CS.COOKIE_DB_NAME).exists()


def test_the_probe_does_not_touch_the_archive_it_inspects(appdata):
    """A guard that modifies what it is guarding is not a guard.

    A WAL-mode archive carries `-wal`/`-shm` siblings, and a plain `mode=ro`
    sqlite open locks it and materialises/expands that `-shm`. Measured
    2026-10-28: an existing 32-byte `-shm` became 32 KiB, which a disk-usage
    test noticed before anyone noticed the side effect (`test_disk_router`
    started failing on a fake archive it had just written). The probe now reads
    a copy, so not even a lock is taken.
    """
    legacy = appdata / CS.LEGACY_COOKIE_DB_NAME
    _make_archive_db(legacy)
    # The writer connection stays OPEN: a clean close checkpoints and deletes
    # `-wal`, and an archive with no `-wal`/`-shm` cannot show the side effect.
    # This is also the realistic shape — the live archive is open while the app
    # probes the app-data directory.
    writer = sqlite3.connect(str(legacy))
    try:
        writer.execute("PRAGMA journal_mode=WAL")
        writer.execute("INSERT INTO videos VALUES ('wal','twitch')")
        writer.commit()
        before = {p.name: p.stat().st_size for p in sorted(appdata.glob("archive.db*"))}
        assert "archive.db-wal" in before, f"fixture must be in WAL mode: {before}"

        assert CS.migrate_legacy_cookie_db(CS._db_path()) is False

        after = {p.name: p.stat().st_size for p in sorted(appdata.glob("archive.db*"))}
        assert after == before, f"the probe changed the archive: {before} -> {after}"
        assert not (appdata / CS.COOKIE_DB_NAME).exists()
    finally:
        writer.close()


def test_a_cookie_store_that_only_reached_the_wal_is_still_migrated(appdata):
    """The probe must honour `-wal`, so it reads a COPY instead of `immutable=1`.

    A killed process leaves the newest schema and rows in `-wal` only. A
    decision probe opened with `immutable=1` does not read the WAL, so it sees
    no `session_cookies` table and silently skips a store that IS a store — the
    owner's cookies would then look "never exported". Reading a byte copy gets
    both properties: the original is not touched and the WAL counts.
    """
    legacy = appdata / CS.LEGACY_COOKIE_DB_NAME
    writer = sqlite3.connect(str(legacy))
    try:
        writer.execute("PRAGMA journal_mode=WAL")
        writer.executescript(CS.SCHEMA)
        writer.execute(
            "INSERT INTO session_cookies (platform, name, domain, path, secure, "
            "http_only, value_enc, expires, updated_at) "
            "VALUES ('twitch','auth-token','.twitch.tv','/',1,1,'enc',NULL,'2026-10-28T00:00:00Z')"
        )
        writer.commit()
        assert legacy.with_name("archive.db-wal").stat().st_size > 0

        assert CS.migrate_legacy_cookie_db(CS._db_path()) is True
    finally:
        writer.close()

    con = sqlite3.connect(str(appdata / CS.COOKIE_DB_NAME))
    try:
        rows = con.execute("SELECT platform, name FROM session_cookies").fetchall()
    finally:
        con.close()
    assert rows == [("twitch", "auth-token")]


def test_migration_is_skipped_when_the_new_file_already_exists(appdata):
    legacy = appdata / CS.LEGACY_COOKIE_DB_NAME
    _make_cookie_db(legacy)
    new = appdata / CS.COOKIE_DB_NAME
    _make_cookie_db(new)
    con = sqlite3.connect(str(new))
    try:
        con.execute(
            "INSERT INTO session_cookies (platform, name, domain, path, secure, "
            "http_only, value_enc, expires, updated_at) "
            "VALUES ('twitch','auth-token','.twitch.tv','/',1,1,'newer',NULL,'2026-10-28T01:00:00Z')"
        )
        con.commit()
    finally:
        con.close()

    assert CS.migrate_legacy_cookie_db(new) is False
    con = sqlite3.connect(f"file:{new}?mode=ro", uri=True)
    try:
        names = sorted(r[0] for r in con.execute("SELECT name FROM session_cookies"))
    finally:
        con.close()
    assert names == ["SID", "auth-token"], "an existing store must not be overwritten"


def test_open_creates_the_new_name_and_migrates_in_one_go(appdata):
    legacy = appdata / CS.LEGACY_COOKIE_DB_NAME
    _make_cookie_db(legacy)

    con = CS.get_conn()

    assert con.execute("SELECT COUNT(*) FROM session_cookies").fetchone()[0] == 1
    assert (appdata / CS.COOKIE_DB_NAME).is_file()
    assert os.path.exists(legacy), "the legacy file survives the real open path too"


def test_the_override_path_never_triggers_a_migration(appdata, monkeypatch, tmp_path):
    """An explicit VODRIP_COOKIE_DB is the user's answer; do not guess next to it."""
    _make_cookie_db(appdata / CS.LEGACY_COOKIE_DB_NAME)
    elsewhere = tmp_path / "explicit" / "c.db"
    monkeypatch.setenv("VODRIP_COOKIE_DB", str(elsewhere))

    assert CS.migrate_legacy_cookie_db(elsewhere) is False
    assert not elsewhere.exists()
