"""At-rest session key contract: per-install secret + legacy row migration.

The old derivation (hostname + a public constant) made every cookies.db
self-decrypting. These tests refuse both halves of that defect: a fresh row
must depend on a secret kept outside the DB, and a row written by the old
build must still be readable and be rewritten on first open.
"""
import base64
import hashlib
import os
import socket
import sqlite3
import stat

import pytest
from cryptography.fernet import Fernet, InvalidToken

from services import cookie_store, token_crypto

PLAINTEXT = "owner-session-value-123"
COOKIE = {
    "name": "SID",
    "domain": ".youtube.com",
    "path": "/",
    "secure": True,
    "httpOnly": True,
    "value": PLAINTEXT,
    "expirationDate": 1900000000,
}
_LEGACY_SALT = "::vodrip::token::v1"


def _fernet(key: bytes) -> Fernet:
    return Fernet(base64.urlsafe_b64encode(key))


def _legacy_key() -> bytes:
    """Independently reconstruct the old public derivation (no module helper)."""
    return hashlib.sha256(
        (socket.gethostname() + _LEGACY_SALT).encode()
    ).digest()


def _legacy_ciphertext(plaintext: str) -> str:
    return _fernet(_legacy_key()).encrypt(plaintext.encode()).decode()


@pytest.fixture
def isolated_install(monkeypatch, tmp_path):
    app = tmp_path / "appdata"
    app.mkdir()
    db = app / "cookies.db"
    monkeypatch.setenv("VODRIP_APP_DATA", str(app))
    monkeypatch.setenv("VODRIP_COOKIE_DB", str(db))
    token_crypto._KEY_CACHE = None
    token_crypto._INSTALL_KEY_CACHE = None
    yield app, db
    cookie_store.close_connections()
    token_crypto._KEY_CACHE = None
    token_crypto._INSTALL_KEY_CACHE = None


def _seed_legacy_row(db, ciphertext: str) -> None:
    conn = sqlite3.connect(str(db))
    try:
        conn.executescript(cookie_store.SCHEMA)
        conn.execute(
            """INSERT INTO session_cookies
               (platform, name, domain, path, secure, http_only,
                value_enc, expires, updated_at)
               VALUES ('youtube', 'SID', '.youtube.com', '/', 1, 1, ?, NULL,
                       '2026-01-01T00:00:00+00:00')""",
            (ciphertext,),
        )
        conn.commit()
    finally:
        conn.close()


def test_existing_legacy_row_survives_key_migration(isolated_install):
    app, db = isolated_install
    old_ct = _legacy_ciphertext(PLAINTEXT)
    _seed_legacy_row(db, old_ct)

    # First open under the new build: the row predates the per-install key.
    cookie_store.close_connections()
    rows = cookie_store.list_cookies("youtube")
    assert [r["value"] for r in rows] == [PLAINTEXT], "existing session must not break"

    raw = sqlite3.connect(str(db)).execute(
        "SELECT value_enc FROM session_cookies WHERE name = 'SID'"
    ).fetchone()[0]
    assert raw != old_ct, "legacy ciphertext must be rewritten under the per-install key"
    with pytest.raises(InvalidToken):
        _fernet(_legacy_key()).decrypt(raw.encode())
    key = (app / "token.key").read_bytes()
    assert len(key) == 32
    assert _fernet(key).decrypt(raw.encode()).decode() == PLAINTEXT

    # Reopening a second time must remain readable and leave the row alone.
    cookie_store.close_connections()
    after = sqlite3.connect(str(db)).execute(
        "SELECT value_enc FROM session_cookies WHERE name = 'SID'"
    ).fetchone()[0]
    assert [r["value"] for r in cookie_store.list_cookies("youtube")] == [PLAINTEXT]
    assert sqlite3.connect(str(db)).execute(
        "SELECT value_enc FROM session_cookies WHERE name = 'SID'"
    ).fetchone()[0] == after


def test_fresh_row_uses_random_per_install_secret(isolated_install, monkeypatch):
    app, _ = isolated_install
    ciphertext = token_crypto.encrypt_token(PLAINTEXT)
    assert token_crypto.decrypt_token(ciphertext) == PLAINTEXT

    with pytest.raises(InvalidToken):
        _fernet(_legacy_key()).decrypt(ciphertext.encode())

    key_path = app / "token.key"
    assert key_path.is_file(), "secret must live in the app-data root, not in the DB"
    key = key_path.read_bytes()
    assert len(key) == 32
    if os.name != "nt":
        assert stat.S_IMODE(key_path.stat().st_mode) == 0o600
    assert _fernet(key).decrypt(ciphertext.encode()).decode() == PLAINTEXT

    # A different install generates a different secret; it cannot read our row.
    other = app.parent / "other-install"
    other.mkdir()
    monkeypatch.setenv("VODRIP_APP_DATA", str(other))
    token_crypto._INSTALL_KEY_CACHE = None
    other_ciphertext = token_crypto.encrypt_token("other-install-value")
    assert other_ciphertext != ciphertext
    with pytest.raises(InvalidToken):
        _fernet(key).decrypt(other_ciphertext.encode())


def test_copied_db_without_install_key_cannot_decrypt(isolated_install, monkeypatch):
    app, db = isolated_install
    assert cookie_store.upsert_cookies([COOKIE]) == (1, 0)

    foreign = app.parent / "foreign-install"
    foreign.mkdir()
    foreign_db = foreign / "cookies.db"
    src = sqlite3.connect(str(db))
    dst = sqlite3.connect(str(foreign_db))
    try:
        src.backup(dst)  # WAL-safe copy: a byte copy can miss committed rows
    finally:
        dst.close()
        src.close()

    monkeypatch.setenv("VODRIP_APP_DATA", str(foreign))
    monkeypatch.setenv("VODRIP_COOKIE_DB", str(foreign_db))
    cookie_store.close_connections()
    token_crypto._INSTALL_KEY_CACHE = None
    assert cookie_store.list_cookies("youtube") == [], (
        "cookies.db alone must not decrypt a fresh install's rows"
    )