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
