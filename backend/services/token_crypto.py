"""Fernet encryption for stored session tokens at rest.

The key is a random per-install secret in the app-data root (``token.key``,
created owner-only). It is deliberately NOT derived from the hostname and a
public constant: a stolen cookies.db must not be self-decrypting. Rows written
by the old derivation are still readable and are rewritten under the new key
on the first cookie-store open (``cookie_store._migrate_token_key_rows``).
Callers keep the same encrypt/decrypt API.
"""
from __future__ import annotations

import base64
import hashlib
import os
import secrets
import socket
import time
from pathlib import Path

from services.settings import _get_appdata_dir

KEY_FILE_NAME = "token.key"
_KEY_LEN = 32
_LEGACY_SALT = "::vodrip::token::v1"

# Legacy derivation, kept ONLY so old rows can still be read and rewritten.
_KEY_CACHE: bytes | None = None
# Cached secret, keyed by the resolved file path: tests and portable installs
# rebind VODRIP_APP_DATA inside one process.
_INSTALL_KEY_CACHE: tuple[Path, bytes] | None = None


class CookieDecryptError(ValueError):
    """Raised when a stored ciphertext cannot be decrypted (corrupt or foreign)."""


def _legacy_key() -> bytes:
    global _KEY_CACHE
    if _KEY_CACHE is None:
        _KEY_CACHE = hashlib.sha256(
            (socket.gethostname() + _LEGACY_SALT).encode()
        ).digest()
    return _KEY_CACHE


def _key_path() -> Path:
    return _get_appdata_dir() / KEY_FILE_NAME


def _read_install_key(path: Path) -> bytes | None:
    try:
        data = path.read_bytes()
    except OSError:
        return None
    return data if len(data) == _KEY_LEN else None


def _write_secret(fd: int, secret: bytes) -> None:
    with os.fdopen(fd, "wb") as fh:
        fh.write(secret)
        fh.flush()
        os.fsync(fh.fileno())


def _create_install_key(path: Path) -> bytes:
    """Create the key file once, owner-only; a racing process reads the winner.

    O_EXCL makes the create atomic, so two first-run processes cannot silently
    end up with different secrets. A short/invalid existing file can only come
    from an interrupted write; it is replaced with a fresh secret.
    """
    secret = secrets.token_bytes(_KEY_LEN)
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    except FileExistsError:
        existing = None
        for _ in range(5):
            existing = _read_install_key(path)
            if existing is not None:
                return existing
            time.sleep(0.01)  # the creator may still be flushing its write
        tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        _write_secret(fd, secret)
        try:
            os.replace(tmp, path)
        except OSError:
            try:
                os.unlink(tmp)
            except OSError:
                pass
            existing = _read_install_key(path)
            if existing is not None:
                return existing
            raise
        return secret
    _write_secret(fd, secret)
    try:
        os.chmod(path, 0o600)  # enforce restrictive mode regardless of umask
    except OSError:
        pass
    return secret


def _install_key() -> bytes:
    global _INSTALL_KEY_CACHE
    path = _key_path()
    if _INSTALL_KEY_CACHE is not None and _INSTALL_KEY_CACHE[0] == path:
        return _INSTALL_KEY_CACHE[1]
    secret = _read_install_key(path)
    if secret is None:
        secret = _create_install_key(path)
    _INSTALL_KEY_CACHE = (path, secret)
    return secret


def _fernet(secret: bytes):
    from cryptography.fernet import Fernet

    return Fernet(base64.urlsafe_b64encode(secret))


def encrypt_token(plaintext: str | None) -> str | None:
    """Return base64-encoded Fernet ciphertext under the per-install key."""
    if plaintext is None:
        return None
    return _fernet(_install_key()).encrypt(plaintext.encode()).decode()


def decrypt_token(ciphertext: str | None) -> str | None:
    """Decrypt with the per-install key, falling back to the legacy derivation.

    The fallback is what keeps rows written before the per-install key readable
    until the store rewrites them. Raises CookieDecryptError on any failure —
    callers must not treat undecryptable ciphertext as a cookie value.
    """
    if ciphertext is None:
        return None
    raw = ciphertext.encode()
    try:
        return _fernet(_install_key()).decrypt(raw).decode()
    except Exception:  # noqa: BLE001 - a legacy row is not necessarily corrupt
        pass
    try:
        return _fernet(_legacy_key()).decrypt(raw).decode()
    except Exception as exc:  # noqa: BLE001 - normalized to the public error
        raise CookieDecryptError("invalid token ciphertext") from exc


def reencrypt_token(ciphertext: str | None) -> str | None:
    """Return ciphertext under the per-install key, unchanged if already current.

    Raises CookieDecryptError when neither key can read the value; the store
    leaves such rows to its existing undecryptable-row purge.
    """
    if ciphertext is None:
        return None
    raw = ciphertext.encode()
    try:
        _fernet(_install_key()).decrypt(raw)
        return ciphertext
    except Exception:  # noqa: BLE001 - probe: is this a legacy-derived row?
        return encrypt_token(decrypt_token(ciphertext))