r"""Session cookie bridge store — per-platform keep-listed cookies, encrypted at rest.

The local extension (Get-cookies.txt-LOCALLY fork) pushes cookie diffs for
kick.com / youtube.com / twitch.tv; this service keeps only the names each
downloader actually needs (see KEEP_LISTS) and stores values AES-encrypted
via token_crypto (random per-install key file, no user password).

Storage: `%APPDATA%/VOD.RIP/cookies.db` — its OWN file, NOT the archive.
Override with VODRIP_COOKIE_DB (the module self-check uses it to stay off the
real store).

This module used to default to `archive.db`, the archive's own filename, and
that collision is why `%APPDATA%\VOD.RIPrchive.db` existed as a 24 KB file
with one table (`session_cookies`) and no `videos` - a path that lies to every
reader that resolves "the archive" by name (measured 2026-10-28, fixed in
`migrate_legacy_cookie_db`, §72). Cookies written under the old name are copied
across on first open; the old file is left where it is.
"""
from __future__ import annotations

import hashlib
import logging
import os
import re
import shutil
import sqlite3
import tempfile
import threading
import time
from pathlib import Path
from typing import Any, Optional

from services.token_crypto import (
    CookieDecryptError,
    decrypt_token,
    encrypt_token,
    reencrypt_token,
)
from services.settings import _get_appdata_dir

logger = logging.getLogger(__name__)

PLATFORMS = ("youtube", "twitch", "kick")

# Printable ASCII cookie names ([ -~]) minus RFC 6265 separator characters.
_COOKIE_NAME_RE = re.compile(r"^[!#$%&'*+\-.0-9A-Z^_`a-z|~]+$")
_MAX_COOKIE_VALUE_LEN = 8192
_MAX_DOMAIN_LEN = 253
_MAX_PATH_LEN = 4096

# Per-platform keep-lists — the ONLY cookie names the bridge accepts/stores.
#
# kick.com: the names the site ACTUALLY sets. Measured 2026-10-30 over CDP
#   against the owner's live profile (Storage.getCookies, names only): the
#   browser holds `kick_session`, `kick_session_id` and `session_token` — it
#   holds NO `auth_token` and NO `g_session`. Those two names are the 2024
#   spelling and are kept only so an import from an old jar still lands; on
#   their own they made the bridge store ZERO Kick cookies while the owner was
#   logged in, which is why Kick downloads ran anonymous (no sub-only, no
#   age-gated) with `kick: {count: 0}` in /api/session/cookies/status.
#   Deliberately NOT included: `cf_clearance` (Cloudflare clears it on a UA/IP
#   mismatch, so replaying it in a yt-dlp jar turns a 200 into a 403).
# youtube.com: the SID family the innertube client needs, plus the
#   visitor-id cookie yt-dlp falls back to, plus PREF (region/hl and the
#   consent bit — without it the consent wall replays on every request).
# twitch.tv: auth-token (session token) + sp (device id, needed for GQL requests).
KEEP_LISTS: dict[str, frozenset[str]] = {
    "kick": frozenset({
        "kick_session", "kick_session_id", "session_token",
        "auth_token", "g_session",
    }),
    "youtube": frozenset({
        "SID", "__Secure-1PAPISID", "__Secure-3PAPISID", "APISID", "SAPISID",
        "HSID", "SSID", "__Secure-1PSID", "__Secure-3PSID", "VISITOR_INFO1_LIVE",
        # Rotation + continuity cookies. Measured in the owner's profile on
        # 2026-10-21 (CDP, names only): the browser holds __Secure-1PSIDTS,
        # __Secure-3PSIDTS, __Secure-1PSIDCC, __Secure-3PSIDCC, SIDCC and
        # LOGIN_INFO, and this list dropped ALL of them. Google rotates
        # PSIDTS to keep a session alive; an exported jar carrying only the
        # static login cookies (SID/HSID/SSID/APISID/SAPISID/PSID) is the
        # documented shape of a session that "looks logged out", and this app
        # answers that with a bot gate and a 360p-only ladder.
        "__Secure-1PSIDTS", "__Secure-3PSIDTS",
        "__Secure-1PSIDCC", "__Secure-3PSIDCC", "SIDCC", "LOGIN_INFO",
        "PREF",
    }),
    "twitch": frozenset({"auth-token", "sp"}),
}

SCHEMA = """
CREATE TABLE IF NOT EXISTS session_cookies (
  platform   TEXT NOT NULL CHECK (platform IN ('youtube','twitch','kick')),
  name       TEXT NOT NULL,
  domain     TEXT NOT NULL,
  path       TEXT NOT NULL DEFAULT '/',
  secure     INTEGER NOT NULL DEFAULT 0,
  http_only  INTEGER NOT NULL DEFAULT 0,
  value_enc  TEXT NOT NULL,
  expires    REAL,
  updated_at TEXT NOT NULL,
  PRIMARY KEY (platform, name, domain)
);
CREATE INDEX IF NOT EXISTS idx_session_cookies_platform ON session_cookies(platform);
"""


# The cookie store is NOT the archive, and it must not be NAMED like one.
#
# This default used to be `archive.db`, i.e. the exact filename that every other
# reader - archive_db's migration chain, `backend/tests/test_preview_panel.py`,
# AGENTS.md's own "live archive.db lives on H:" section - treats as the video
# archive. Measured on this box 2026-10-28: `%APPDATA%\VOD.RIPrchive.db` is
# 24 KB with ONE table (`session_cookies`) and no `videos`/`transcripts`, so a
# reader that resolved the archive there saw an "archive" with no videos, and
# the panel test died at COLLECTION with `no such table: transcripts`.
#
# A path that lies is worse than a path that is missing: the live app resolves
# the archive through `disk_hygiene.data_dir()` (H:) so nothing was corrupted
# here, but the collision is one fallback away from writing cookies into a real
# archive, or reading an empty one as the owner's library.
COOKIE_DB_NAME = "cookies.db"
# What the name used to be, kept ONLY so an existing install keeps its cookies.
LEGACY_COOKIE_DB_NAME = "archive.db"


def _db_path() -> Path:
    override = os.environ.get("VODRIP_COOKIE_DB", "").strip()
    if override:
        return Path(override)
    return _get_appdata_dir() / COOKIE_DB_NAME


def _tables(path: Path) -> set:
    """Table names in `path`, read-only. Empty set on any failure."""
    try:
        con = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=5.0)
    except Exception:  # noqa: BLE001 - a probe must never break startup
        return set()
    try:
        return {str(r[0]) for r in con.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    except Exception:  # noqa: BLE001
        return set()
    finally:
        try:
            con.close()
        except Exception:  # noqa: BLE001
            logger.debug("cookie_store: swallowed in a best-effort path", exc_info=True)


# A cookie store is ~24 KB (measured 2026-10-28: 24 576 B, one table). The live
# archive is ~10 GB. The probe below copies the candidate before opening it, so
# this bound is what keeps a real archive from ever being copied: above it the
# file is left alone without a single read of its pages.
_LEGACY_PROBE_MAX_BYTES = 64 * 1024 * 1024


def _legacy_probe_tables(legacy: Path) -> set:
    """Table names of `legacy`, decided **on a copy** - the original is never opened.

    Why a copy and not `immutable=1` on the original: `immutable=1` does keep
    sqlite from locking the file and from creating/resizing `-shm`, but it also
    means an uncheckpointed `-wal` is not read - so a real cookie store whose
    schema only reached the WAL would read as "not a cookie store" and be
    silently skipped. Reading a byte copy gets both properties: nothing is
    written to or locked in the original, and the WAL is honoured.

    (A plain `mode=ro` open of the original is NOT acceptable: measured
    2026-10-28, it expanded an archive's 32-byte `-shm` to its 32 KiB mapping
    size and made `test_disk_router` fail on a file it had just written.)

    Cost is bounded twice: `_LEGACY_PROBE_MAX_BYTES` refuses without copying, and
    `-shm` is not copied at all (it is a mapped index, rebuilt on demand).
    """
    files = [legacy]
    wal = legacy.with_name(legacy.name + "-wal")
    if wal.is_file():
        files.append(wal)
    try:
        total = sum(f.stat().st_size for f in files)
    except OSError:
        return set()
    if total > _LEGACY_PROBE_MAX_BYTES:
        return set()          # far too big to be a cookie store: leave it alone
    tmp = Path(tempfile.mkdtemp(prefix="vodrip-legacy-probe-"))
    try:
        # One retry, because the source may be open in another process: Windows
        # answers a concurrent read with a sharing violation rather than with a
        # torn copy. A failed probe is not unsafe, but it strands the cookies
        # until the next `get_conn` (migrate runs there), so a transient lock
        # should not be the answer on the one run that could have migrated.
        for attempt in (0, 1):
            try:
                for f in files:
                    shutil.copy2(f, tmp / f.name)
                break
            except OSError:
                if attempt:
                    raise
                time.sleep(0.05)
        return _tables(tmp / legacy.name)
    except Exception:  # noqa: BLE001 - a probe that fails decides nothing
        return set()
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def migrate_legacy_cookie_db(path: Path) -> bool:
    """Copy cookies out of the old `archive.db` name, if that is what it is.

    Returns True when a migration happened. Three rules, all load-bearing:

    * **Only a cookie store is migrated.** The file must carry `session_cookies`
      and must NOT carry `videos`; a real archive is never copied, never
      modified and never deleted - the owner's data is not ours to move.
    * **The legacy file is left exactly as it is.** This writes the new file and
      says so in one log line; a migration that deletes its source is a bug.
    * **sqlite's backup API, not a file copy.** The legacy file is WAL, so a
      byte copy can miss rows still in `-wal`.
    """
    if os.environ.get("VODRIP_COOKIE_DB", "").strip():
        return False          # an explicit path is the user's answer, not a guess
    legacy = path.parent / LEGACY_COOKIE_DB_NAME
    if path.exists() or not legacy.is_file():
        return False
    tables = _legacy_probe_tables(legacy)
    if "session_cookies" not in tables or "videos" in tables:
        return False
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        src = sqlite3.connect(f"file:{legacy}?mode=ro", uri=True, timeout=10.0)
        try:
            dst = sqlite3.connect(str(path), timeout=10.0)
            try:
                src.backup(dst)
            finally:
                dst.close()
        finally:
            src.close()
    except Exception as exc:  # noqa: BLE001 - never block startup on a migration
        logger.warning("cookie store migration failed (%s): %s", legacy, exc)
        return False
    logger.info(
        "cookie store migrated %s -> %s (legacy file left in place)", legacy, path
    )
    return True


_lock = threading.RLock()
_conn: Optional[sqlite3.Connection] = None
_conn_path: Optional[Path] = None   # the file `_conn` actually opened
_schema_ready = False
# Every connection this module hands out. A TEST fixture rebinds the store by
# assigning ``_conn = None`` (e.g. tests/test_cookie_bridge.py:26) to force the
# next call onto a new path — that orphans the old connection, and a
# refcount-only object would then sit in a reference CYCLE until the cyclic
# collector happened to run, keeping cookies.db locked on Windows long after
# the module no longer points at it. The registry holds a strong reference, so
# close_connections() can name and close exactly that orphan. Same arrangement
# as archive_db._conns.
_conns: list[sqlite3.Connection] = []

# Last accepted normalized payload hash per (database file, platform). Keyed by
# path so a rebound test DB cannot inherit a hit from a previous file.
_payload_cache: dict[tuple[str, str], str] = {}


def _migrate_token_key_rows(conn: sqlite3.Connection) -> int:
    """Rewrite old hostname-derived ciphertexts under the per-install key.

    Runs once per connection/schema init, before any read, so an install that
    upgrades in place keeps its sessions. Rows neither key can read are left
    untouched — the existing undecryptable-row purge owns those. Returns the
    number of rewritten rows (0 on an already-migrated store).
    """
    rows = conn.execute(
        "SELECT platform, name, domain, value_enc FROM session_cookies"
    ).fetchall()
    updates: list[tuple] = []
    for row in rows:
        try:
            current = reencrypt_token(row["value_enc"])
        except CookieDecryptError:
            continue
        if current != row["value_enc"]:
            updates.append((current, row["platform"], row["name"], row["domain"]))
    if updates:
        with conn:
            conn.executemany(
                "UPDATE session_cookies SET value_enc = ? "
                "WHERE platform = ? AND name = ? AND domain = ?",
                updates,
            )
    return len(updates)


def get_conn() -> sqlite3.Connection:
    """Shared WAL connection, schema initialized on first use (same pattern
    as archive_db — two module-level connections to one WAL file are safe)."""
    global _conn, _schema_ready, _conn_path
    with _lock:
        path = _db_path()
        if _conn is not None and _conn_path != path:
            # The cached connection answers for a DIFFERENT file than the one
            # this call names. In the app the path never moves, so this only
            # fires when something rebinds it (a test, VODRIP_COOKIE_DB, the
            # self-check) - and answering from the old file is not a stale
            # cache, it is the wrong database: measured 2026-11-08, an arm that
            # set the env and called counts() asserted `db.exists()` and failed
            # because the shared connection had opened the PREVIOUS test's file.
            # Rebinding here is cheaper than every caller remembering
            # `cookie_store._conn = None` (two fixtures already forgot).
            try:
                _conn.close()
            except sqlite3.Error:
                pass
            _conn = None
            _schema_ready = False
        if _conn is None:
            path.parent.mkdir(parents=True, exist_ok=True)
            migrate_legacy_cookie_db(path)
            # check_same_thread=False: download workers + ASGI request threads
            # (and pytest's per-test loop threads) all share this one lazy
            # connection; every access is serialized by _lock below, same
            # arrangement archive_db.py already uses for its worker threads.
            conn = sqlite3.connect(str(path), timeout=10.0, check_same_thread=False)
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("PRAGMA busy_timeout=10000")
            conn.execute("PRAGMA synchronous=NORMAL")
            _conn = conn
            _conn_path = path
            _conns.append(conn)
        if not _schema_ready:
            # Schema init lives here (once): the connect branch above used to
            # executescript() too, doubling the cost of the first get_conn.
            _conn.executescript(SCHEMA)
            _conn.commit()
            _migrate_token_key_rows(_conn)
            _schema_ready = True
        return _conn


def close_connections() -> int:
    """Close EVERY connection this module ever opened; return the count.

    The app process lives forever and never needs this; the TEST process does.
    A sqlite handle is refcount-only, so a connection orphaned by a fixture
    that nils ``_conn`` keeps the file locked until the CYCLIC collector runs —
    on Windows that meant cookies.db was still open at session end, the scratch
    dir could not be deleted, and one dir leaked per run. Tracking each
    connection in ``_conns`` makes the orphan nameable, so teardown closes it
    deterministically instead of hoping for a gc pass.

    Idempotent: the next get_conn() re-opens and re-runs the (idempotent)
    SCHEMA, which is why the self-check below can call this instead of
    hand-rolling the same teardown.
    """
    global _conn, _schema_ready
    with _lock:
        _conn = None
        _schema_ready = False
        _payload_cache.clear()
        conns, _conns[:] = list(_conns), []
    closed = 0
    for conn in conns:
        try:
            conn.close()
            closed += 1
        except sqlite3.Error:
            logger.debug("cookie_store: swallowed in a best-effort path", exc_info=True)
    return closed


def _execute(sql: str, params: Any = ()) -> sqlite3.Cursor:
    with _lock:
        cur = get_conn().execute(sql, params)
        get_conn().commit()
        return cur


def _query(sql: str, params: Any = ()) -> list[sqlite3.Row]:
    with _lock:
        return get_conn().execute(sql, params).fetchall()


# --- platform mapping ------------------------------------------------------

_DOMAIN_SUFFIXES = (("kick.com", "kick"), ("youtube.com", "youtube"), ("twitch.tv", "twitch"))


def platform_for_domain(domain: str) -> Optional[str]:
    """Map a cookie domain to a platform, or None for unrelated domains.

    Accepts the bare host, a leading-dot domain (`.youtube.com`) and
    subdomains (`www.youtube.com`, `m.twitch.tv`). Exact/`.`-boundary
    suffix match so `notyoutube.com` is never misread as youtube.com.
    """
    d = (domain or "").strip().lower().lstrip(".")
    if not d:
        return None
    for suffix, platform in _DOMAIN_SUFFIXES:
        if d == suffix or d.endswith("." + suffix):
            return platform
    return None


def is_kept(platform: str, name: str) -> bool:
    return (name or "") in KEEP_LISTS.get(platform, frozenset())


def _valid_cookie_name(name: str) -> bool:
    return bool(name) and len(name) <= 4096 and _COOKIE_NAME_RE.match(name) is not None


def _valid_domain(domain: str) -> bool:
    if not domain or len(domain) > _MAX_DOMAIN_LEN:
        return False
    return all(0x20 < ord(c) < 0x7F and c not in " \t" for c in domain)


def _valid_path(path: str) -> bool:
    if not path or len(path) > _MAX_PATH_LEN or not path.startswith("/"):
        return False
    return all(0x20 <= ord(c) < 0x7F for c in path)


def _valid_expiration(expires: object) -> bool:
    if expires is None:
        return True
    try:
        float(expires)
    except (TypeError, ValueError):
        return False
    return True


def _purge_row(platform: str, name: str, domain: str) -> None:
    with _lock:
        get_conn().execute(
            "DELETE FROM session_cookies WHERE platform = ? AND name = ? AND domain = ?",
            (platform, name, domain),
        )
        get_conn().commit()
        _payload_cache.pop((str(_db_path()), platform), None)


def _purge_undecryptable_rows(platform: Optional[str] = None) -> int:
    """Delete rows whose value_enc cannot be decrypted; returns rows removed."""
    sql = "SELECT platform, name, domain, value_enc FROM session_cookies"
    params: tuple = ()
    if platform:
        sql += " WHERE platform = ?"
        params = (platform,)
    purged = 0
    with _lock:
        conn = get_conn()
        rows = conn.execute(sql, params).fetchall()
        for row in rows:
            try:
                decrypt_token(row["value_enc"])
            except CookieDecryptError:
                conn.execute(
                    "DELETE FROM session_cookies WHERE platform = ? AND name = ? AND domain = ?",
                    (row["platform"], row["name"], row["domain"]),
                )
                purged += 1
        if purged:
            conn.commit()
    return purged


def _decrypt_row_value(row: sqlite3.Row) -> Optional[str]:
    """Decrypt one row; purge and return None when ciphertext is unreadable."""
    try:
        return decrypt_token(row["value_enc"])
    except CookieDecryptError:
        _purge_row(row["platform"], row["name"], row["domain"])
        logger.warning(
            "purged undecryptable cookie row platform=%s name=%s domain=%s",
            row["platform"], row["name"], row["domain"],
        )
        return None


# --- storage ---------------------------------------------------------------

def upsert_cookies(cookies: list[dict]) -> tuple[int, int]:
    """Store keep-listed, platform-normalized cookies.

    Drops (and returns as ``dropped``) cookies for unrelated domains, names
    outside the platform keep-list, or entries that fail boundary validation
    (name charset, value length, domain/path shape, expirationDate type) — the
    extension pre-filters; this is the authoritative second gate.
    Returns (accepted, dropped).

    Heartbeat de-dupe: a payload whose normalized (name, domain, path, value,
    expirationDate) tuples hash to the last accepted payload for EVERY platform
    in it opens no connection and starts no transaction. Expiry is INCLUDED
    deliberately: a genuine expiry refresh changes the hash and is written; a
    byte-identical extension heartbeat costs nothing. Counts are recomputed
    from that same payload, so a hit returns exactly the previous counts.
    """
    accepted = 0
    pending: dict[str, list[tuple]] = {}
    fingerprints: dict[str, list[tuple]] = {}
    db_key = str(_db_path())

    for c in cookies or []:
        if not isinstance(c, dict):
            continue
        name = (c.get("name") or "").strip()
        domain = (c.get("domain") or "").strip().lower()
        value = c.get("value")
        path = str(c.get("path") or "/")
        expires = c.get("expirationDate")
        if (
            value is None
            or not _valid_cookie_name(name)
            or not _valid_domain(domain)
            or not _valid_path(path)
            or not _valid_expiration(expires)
            or not isinstance(value, str)
            or len(value) > _MAX_COOKIE_VALUE_LEN
        ):
            continue
        platform = platform_for_domain(domain)
        if platform is None or not is_kept(platform, name):
            continue
        try:
            expires_f = float(expires) if expires is not None else None
        except (TypeError, ValueError):
            continue
        fingerprints.setdefault(platform, []).append(
            (name, domain, path, value, expires_f)
        )
        pending.setdefault(platform, []).append((
            platform, name, domain, path,
            1 if c.get("secure") else 0,
            1 if c.get("httpOnly") else 0,
            value, expires_f, _now_iso(),
        ))
        accepted += 1
    dropped = len(cookies or []) - accepted

    hashes = {
        p: hashlib.sha256(repr(sorted(items)).encode("utf-8")).hexdigest()
        for p, items in fingerprints.items()
    }
    with _lock:
        stale = [
            p for p, digest in hashes.items()
            if _payload_cache.get((db_key, p)) != digest
        ]
    if not stale:
        return accepted, dropped

    rows: list[tuple] = []
    for platform in stale:
        for row in pending[platform]:
            head, value, tail = row[:-3], row[-3], row[-2:]
            rows.append(head + (encrypt_token(value),) + tail)
    # get_conn() takes _lock itself for its open/schema/migrate work. Holding
    # the outer lock across it made a slow first open (or a patched leaf)
    # serialise every concurrent read; here it covers only the transaction.
    conn = get_conn()
    with _lock:
        with conn:  # one commit per POST, all rows or none
            conn.executemany(
                """INSERT INTO session_cookies
                   (platform, name, domain, path, secure, http_only,
                    value_enc, expires, updated_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                   ON CONFLICT(platform, name, domain) DO UPDATE SET
                     path=excluded.path, secure=excluded.secure,
                     http_only=excluded.http_only,
                     value_enc=excluded.value_enc,
                     expires=excluded.expires, updated_at=excluded.updated_at""",
                rows,
            )
        for platform in stale:
            _payload_cache[(db_key, platform)] = hashes[platform]
    return accepted, dropped


def clear(platform: Optional[str] = None) -> int:
    """Delete stored cookies (all platforms, or one). Returns rows removed."""
    with _lock:
        conn = get_conn()
        if platform:
            cur = conn.execute("DELETE FROM session_cookies WHERE platform = ?", (platform,))
        else:
            cur = conn.execute("DELETE FROM session_cookies")
        conn.commit()
        _payload_cache.clear()
        return cur.rowcount


# --- expiry ----------------------------------------------------------------

_last_purge_mono = 0.0
# Lazy purge throttle: cookie expiry is a slow process (session cookies never
# expire; SID lives for ~2 years), so one DELETE per minute per process is far
# more than enough. Reads additionally filter expired rows in SQL, so the
# throttle window never serves a stale cookie.
_PURGE_INTERVAL_S = 60.0


def purge_expired() -> int:
    """Delete rows whose expirationDate has passed; returns rows removed."""
    with _lock:
        cur = get_conn().execute(
            "DELETE FROM session_cookies WHERE expires IS NOT NULL AND expires <= ?",
            (time.time(),),
        )
        get_conn().commit()
        return cur.rowcount


def _purge_expired_lazy() -> None:
    """Throttled purge — runs at most once per _PURGE_INTERVAL_S per process."""
    global _last_purge_mono
    with _lock:
        if time.monotonic() - _last_purge_mono < _PURGE_INTERVAL_S:
            return
        _last_purge_mono = time.monotonic()
    purge_expired()


def counts() -> dict[str, int]:
    """Live (non-expired) cookie counts per platform."""
    _purge_expired_lazy()
    _purge_undecryptable_rows()
    rows = _query(
        "SELECT platform, COUNT(*) AS n FROM session_cookies "
        "WHERE expires IS NULL OR expires > ? GROUP BY platform",
        (time.time(),),
    )
    return {r["platform"]: r["n"] for r in rows}


def status() -> dict[str, dict[str, object]]:
    """Per-platform {count, lastGrabAt, expiredCount} for the /status endpoint.

    ``count`` counts live decryptable rows (expired and undecryptable rows are
    never served), ``expiredCount`` reports how many rows are past their
    expirationDate (extension push may still be on the way), ``lastGrabAt`` is
    the newest updated_at (UTC ISO).
    """
    _purge_expired_lazy()
    _purge_undecryptable_rows()
    now = time.time()
    rows = _query(
        """SELECT platform,
                   SUM(CASE WHEN expires IS NOT NULL AND expires <= ? THEN 0 ELSE 1 END) AS live,
                   SUM(CASE WHEN expires IS NOT NULL AND expires <= ? THEN 1 ELSE 0 END) AS expired,
                   MAX(updated_at) AS last_grab
            FROM session_cookies GROUP BY platform""",
        (now, now),
    )
    out: dict[str, dict[str, object]] = {}
    for r in rows:
        out[r["platform"]] = {
            "count": int(r["live"] or 0),
            "lastGrabAt": r["last_grab"],
            "expiredCount": int(r["expired"] or 0),
        }
    return out


def list_cookies(platform: str) -> list[dict]:
    """Keep-listed rows for one platform with values decrypted.

    Expired and undecryptable rows are skipped (undecryptable rows are lazily
    purged) — a stale SID or corrupt ciphertext must never reach a consumer.
    """
    _purge_expired_lazy()
    _purge_undecryptable_rows(platform)
    rows = _query(
        "SELECT * FROM session_cookies WHERE platform = ? "
        "AND (expires IS NULL OR expires > ?) ORDER BY name, domain",
        (platform, time.time()),
    )
    out = []
    for r in rows:
        value = _decrypt_row_value(r)
        if value is None:
            continue
        out.append({
            "name": r["name"],
            "domain": r["domain"],
            "path": r["path"],
            "secure": bool(r["secure"]),
            "httpOnly": bool(r["http_only"]),
            "value": value,
            "expirationDate": r["expires"],
        })
    return out


# --- Netscape cookies.txt serialization ------------------------------------

NETSCAPE_HEADER = (
    "# Netscape HTTP Cookie File",
    "# https://curl.haxx.se/rfc/cookie_spec.html",
    "# This is a generated file! Do not edit.",
    "",
)


def pull_netscape(platform: str) -> str:
    """Serialize keep-listed cookies for one platform as a cookies.txt.

    ``#HttpOnly_`` prefix on the domain column for httpOnly cookies (curl
    requirement), TRUE/FALSE flags, expirationDate as integer seconds (0 for
    session cookies), leading-dot domains flagged as subdomain-wide.
    """
    lines = list(NETSCAPE_HEADER)
    for c in list_cookies(platform):
        domain = c["domain"]
        if c["httpOnly"]:
            domain = f"#HttpOnly_{domain}"
        include_sub = "TRUE" if c["domain"].startswith(".") else "FALSE"
        secure = "TRUE" if c["secure"] else "FALSE"
        expires = str(int(c["expirationDate"])) if c["expirationDate"] else "0"
        lines.append("\t".join(
            (domain, include_sub, c["path"] or "/", secure, expires, c["name"], c["value"])
        ))
    lines.append("")
    return "\n".join(lines)


def _now_iso() -> str:
    from datetime import datetime, timezone

    return datetime.now(timezone.utc).isoformat(timespec="seconds")


# Module self-check (no network): contract invariants must hold on import.
# Runs against a throwaway DB so the real archive.db is never touched. Gated
# behind VODRIP_COOKIE_SELFCHECK=1 (pytest sets it in backend/conftest.py):
# the suite costs ~1.2s (crypto + sqlite schema) and used to be paid on every
# app boot via deps -> download_manager -> youtube_auth -> cookie_store.
if os.environ.get("VODRIP_COOKIE_SELFCHECK", "0") == "1":
    # --- module self-check (no network) ---------------------------------------
    # Contract invariants must hold on import. Runs against a throwaway DB so the
    # real archive.db is never touched.
    import tempfile  # noqa: E402

    _selfcheck_env = os.environ.get("VODRIP_COOKIE_DB")
    # Disk hygiene: mktemp leaked a .db per import when a process was killed
    # mid-selfcheck (~120 in %TEMP%). A TemporaryDirectory is cleaned on normal
    # exits (finally + GC); kill leftovers share the prefix and are swept by the
    # startup hygiene pass (services/disk_hygiene.py).
    _selfcheck_dir = tempfile.TemporaryDirectory(prefix="vodrip_cookie_selfcheck_")
    _tmp_db = str(Path(_selfcheck_dir.name) / "selfcheck.db")
    os.environ["VODRIP_COOKIE_DB"] = _tmp_db
    try:
        # crypto roundtrip
        _secret = "sup3r-s3cret-kick-token"
        assert decrypt_token(encrypt_token(_secret)) == _secret, "crypto roundtrip must hold"

        # keep-list filtering: random youtube cookies are dropped, SID is kept
        _a, _d = upsert_cookies([
            {"name": "SID", "domain": ".youtube.com", "path": "/", "secure": True,
             "httpOnly": True, "value": "youtube-sid-value", "expirationDate": 1900000000},
            {"name": "random_tracker", "domain": ".youtube.com", "value": "nope"},
            {"name": "auth_token", "domain": ".kick.com", "value": "kick-token",
             "httpOnly": True, "secure": True},
            {"name": "auth-token", "domain": ".twitch.tv", "value": "twitch-token"},
            {"name": "SID", "domain": "evil-youtube.com.evil.example", "value": "phish"},
        ])
        assert _a == 3 and _d == 2, f"keep-list filter must drop 2 of 5, got accepted={_a} dropped={_d}"
        _y = list_cookies("youtube")
        assert [c["name"] for c in _y] == ["SID"], f"youtube keep-list must hold only SID, got {_y}"
        assert _y[0]["value"] == "youtube-sid-value", "decrypted value must round-trip"

        # netscape serialization: httpOnly prefix + flags
        _txt = pull_netscape("kick")
        assert _txt.startswith("# Netscape HTTP Cookie File"), "netscape header required"
        assert "#HttpOnly_.kick.com\tTRUE\t/\tTRUE\t0\tauth_token\tkick-token" in _txt, (
            "httpOnly cookie must serialize with #HttpOnly_ prefix"
        )
        _t = pull_netscape("twitch")
        assert "auth-token\ttwitch-token" in _t.replace("#HttpOnly_", ""), "twitch pull must contain auth-token"
        assert "random_tracker" not in pull_netscape("youtube"), "dropped cookies must never appear"

        # platform mapping boundaries
        assert platform_for_domain("kick.com") == "kick"
        assert platform_for_domain(".youtube.com") == "youtube"
        assert platform_for_domain("www.twitch.tv") == "twitch"
        assert platform_for_domain("notyoutube.com") is None
        assert platform_for_domain("evil.example") is None
    finally:
        clear()
        # Close the selfcheck connection BEFORE deleting its DB — on Windows an
        # open sqlite handle blocks the unlink. (This ordering bug is exactly
        # what leaked the old mktemp .db files into %TEMP%.) Same helper the
        # pytest session teardown uses, so the rule lives in one place.
        close_connections()
        try:
            os.unlink(_tmp_db)
        except OSError:
            logger.debug("cookie_store: swallowed in a best-effort path", exc_info=True)
        if _selfcheck_env is None:
            os.environ.pop("VODRIP_COOKIE_DB", None)
        else:
            os.environ["VODRIP_COOKIE_DB"] = _selfcheck_env
        # Drop the connection that points at the deleted temp DB — the next
        # get_conn() (the real app path) must open a fresh one on the real file.
        try:
            _selfcheck_dir.cleanup()
        except OSError:
            logger.debug("cookie_store: swallowed in a best-effort path", exc_info=True)
