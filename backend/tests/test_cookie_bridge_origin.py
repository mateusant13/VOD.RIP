"""The cookie bridge's extension-identity gate (SecurityReview finding, high).

GET /api/session/cookies/token returns the PAIRED TOKEN, and that token is the
only gate on GET /api/session/cookies/pull, which serves keep-listed session
cookies for kick/youtube/twitch. The route checked only `_require_loopback` +
`cookie_bridge_enabled` -- it never compared the requesting
chrome-extension://<id> origin against the extension this box actually
installed. Two gaps followed:

  * any Origin at all (including a chrome-extension:// id belonging to a
    DIFFERENT extension, which also passes `token mismatch` protection on the
    re-pair path) could read the token;
  * the same un-anchored `chrome-extension://` prefix let any origin
    re-PAIR itself through _pair_token, replacing the installed extension's
    token.

This file binds token issuance and re-pairing to the recorded installed
extension id (`_ext_id()` for the packed crx / `_extension_origin()` for an
observed push) and refuses every other origin.

Run from the worktree root:
    python -m pytest backend/tests/test_cookie_bridge_origin.py -q
"""
from __future__ import annotations

import base64
import hashlib
import io
import json
import os
import struct
import zipfile
from pathlib import Path

import pytest
from httpx import ASGITransport, AsyncClient

from app import app
from deps import settings_mgr
from models.schemas import AppSettings

ALPHABET = "abcdefghijklmnop"

# A foreign chrome-extension id: real ids are sha256(SPKI)[:16] mapped a-p, so
# a 32-char a-p string is a well-formed id that is NOT ours.


def _pem_for(der: bytes) -> str:
    b64 = base64.b64encode(der).decode("ascii")
    lines = [b64[i:i + 64] for i in range(0, len(b64), 64)]
    return "-----BEGIN PUBLIC KEY-----\n" + "\n".join(lines) + "\n-----END PUBLIC KEY-----\n"


def _ext_id_for(der: bytes) -> str:
    digest = hashlib.sha256(der).digest()[:16]
    return "".join(ALPHABET[b >> 4] + ALPHABET[b & 0xF] for b in digest)


def _spki_for(key: bytes) -> bytes:
    """Minimal RSA SPKI DER wrapper around a 32-byte stand-in modulus."""
    inner = _der_tlv(0x02, key) + _der_tlv(0x02, b"\x01\x00\x01")
    algo = _der_tlv(0x30, _der_tlv(0x06, bytes.fromhex("2a864886f70d010101")) + _der_tlv(0x05, b""))
    return _der_tlv(0x30, algo + _der_tlv(0x03, b"\x00" + _der_tlv(0x30, inner)))


def _der_tlv(tag: int, body: bytes) -> bytes:
    return bytes([tag, len(body)]) + body


FOREIGN_EXT_ID = "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
FOREIGN_ORIGIN = f"chrome-extension://{FOREIGN_EXT_ID}"
INSTALLED_ORIGIN = "chrome-extension://" + _ext_id_for(_spki_for(bytes(range(32))))


@pytest.fixture(autouse=True)
def _isolated_state(monkeypatch, tmp_path):
    """Temp settings + cookie DB + crx/pem whose derived id is INSTALLED_ORIGIN's."""
    from routers import cookie_bridge as cb

    original_file = settings_mgr._settings_file
    temp_file = original_file.parent / f"settings_test_origin_{os.getpid()}.json"
    settings_mgr._settings_file = temp_file
    settings_mgr._settings = AppSettings()
    monkeypatch.setenv("VODRIP_COOKIE_DB", str(tmp_path / "cookies.db"))
    monkeypatch.setenv("VODRIP_EXT_CRX", str(tmp_path / "extension.crx"))
    import services.cookie_store as cookie_store_mod
    cookie_store_mod._conn = None
    cookie_store_mod._schema_ready = False

    key = bytes(range(32))  # synthetic key material; `_ext_id()` maps it to an id
    der = _spki_for(key)
    installed = _ext_id_for(der)
    (tmp_path / "extension.pem").write_text(_pem_for(der), encoding="utf-8")
    manifest = {"name": "bridge-origin-test", "version": "9.9.9"}
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("manifest.json", json.dumps(manifest))
    (tmp_path / "extension.crx").write_bytes(
        b"Cr24" + struct.pack("<II", 3, 4) + b"junk" + buf.getvalue()
    )
    assert cb._ext_id() == installed == INSTALLED_ORIGIN.rsplit("/", 1)[-1], (
        "the fixture's crx key pins the installed id"
    )

    with cb._AUTO_INSTALL_LOCK:
        cb._AUTO_INSTALL_STATE.update(
            state="idle", installed=False, extension_id="", error=None,
            started_at=None, finished_at=None,
        )
    yield tmp_path
    settings_mgr._settings_file = original_file
    if temp_file.exists():
        temp_file.unlink(missing_ok=True)


@pytest.fixture
async def client():
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://127.0.0.1") as ac:
        yield ac


async def _pair_with_token(client, token: str = "tok-1"):
    resp = await client.post(
        "/api/session/cookies",
        json={"token": token, "cookies": []},
         timeout=10.0,
    )
    assert resp.status_code == 200
    return resp


# --- /token: only the installed extension may read the paired token ---------

async def test_token_refuses_a_foreign_extension_origin(client):
    """The finding: a chrome-extension:// id that is not the installed one
    must not receive the paired token (the sole gate on /pull's cookies)."""
    await _pair_with_token(client, "tok-1")
    resp = await client.get(
        "/api/session/cookies/token",
        headers={"Origin": FOREIGN_ORIGIN},
         timeout=10.0,
    )
    assert resp.status_code == 403, resp.text
    assert "token" not in resp.text


async def test_token_refuses_a_non_chrome_extension_origin(client):
    await _pair_with_token(client, "tok-1")
    resp = await client.get(
        "/api/session/cookies/token",
        headers={"Origin": "http://localhost:5173"},
         timeout=10.0,
    )
    assert resp.status_code == 403, resp.text


async def test_token_serves_the_installed_extension_origin(client):
    """The real installed extension keeps adopting the backend token."""
    await _pair_with_token(client, "tok-1")
    resp = await client.get(
        "/api/session/cookies/token",
        headers={"Origin": INSTALLED_ORIGIN},
         timeout=10.0,
    )
    assert resp.status_code == 200, resp.text
    assert resp.json()["token"] == "tok-1"


async def test_token_serves_an_extension_that_was_observed_pushing(client, monkeypatch, tmp_path):
    """An unpacked load gets a FOLDER-derived id the packed crx cannot know.

    Until any install fact exists (no staged crx key, no driver run) a push is
    the only evidence there is, so it is accepted; the id it presents then IS
    the installed extension for the rest of this install's life.
    """
    from routers import cookie_bridge as cb

    # No crx staged: nothing has recorded an id yet.
    monkeypatch.setenv("VODRIP_EXT_CRX", str(tmp_path / "no-crx.crx"))
    monkeypatch.setattr(cb, "_ext_id", lambda: "")
    with cb._AUTO_INSTALL_LOCK:
        cb._AUTO_INSTALL_STATE.update(installed=False, extension_id="")

    observed = "bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb"

    resp = await client.post(
        "/api/session/cookies",
        json={"token": "tok-1", "cookies": []},
        headers={"Origin": f"chrome-extension://{observed}"},
         timeout=10.0,
    )
    assert resp.status_code == 200, resp.text
    assert cb._AUTO_INSTALL_STATE["extension_id"] == observed

    got = await client.get(
        "/api/session/cookies/token",
        headers={"Origin": f"chrome-extension://{observed}"},
         timeout=10.0,
    )
    assert got.status_code == 200, got.text
    assert got.json()["token"] == "tok-1"

    # From now on it is the installed one, and a different id is foreign.
    other = await client.get(
        "/api/session/cookies/token",
        headers={"Origin": FOREIGN_ORIGIN},
         timeout=10.0,
    )
    assert other.status_code == 403


async def test_token_still_refuses_the_loopback_app_without_an_extension(client):
    """A loopback caller that is not the extension never sees the token: the
    app's own Settings diagnostics page goes through the extension flow above."""
    await _pair_with_token(client, "tok-1")
    resp = await client.get("/api/session/cookies/token", timeout=10.0)
    assert resp.status_code == 403, resp.text
    assert "token" not in resp.text


async def test_token_refuses_a_disabled_bridge_for_every_origin(client):
    await _pair_with_token(client, "tok-1")
    resp = await client.post("/api/session/cookies/disable", timeout=10.0)
    assert resp.status_code == 200
    for origin in (FOREIGN_ORIGIN, INSTALLED_ORIGIN):
        resp = await client.get(
            "/api/session/cookies/token",
            headers={"Origin": origin},
             timeout=10.0,
        )
        assert resp.status_code == 403, (origin, resp.text)


async def test_token_refuses_a_loopback_client_from_a_remote_host(client):
    await _pair_with_token(client, "tok-1")
    transport = ASGITransport(app=app, client=("8.8.8.8", 12345))
    async with AsyncClient(transport=transport, base_url="http://127.0.0.1") as remote:
        resp = await remote.get(
            "/api/session/cookies/token",
            headers={"Origin": INSTALLED_ORIGIN},
        )
    assert resp.status_code == 403
    assert resp.json()["detail"] == "loopback clients only"


# --- /pair: only the installed extension may re-pair -----------------------

async def test_foreign_extension_origin_cannot_re_pair(client):
    """The other half of the finding: an unknown extension id must not be able
    to replace the paired token."""
    await _pair_with_token(client, "tok-1")
    resp = await client.post(
        "/api/session/cookies",
        json={"token": "tok-2", "cookies": []},
        headers={"Origin": FOREIGN_ORIGIN},
         timeout=10.0,
    )
    assert resp.status_code == 403, resp.text
    assert resp.json()["detail"] == "token mismatch"
    assert settings_mgr.get().cookie_bridge_token == "tok-1"


async def test_web_origin_still_cannot_re_pair(client):
    await _pair_with_token(client, "tok-1")
    resp = await client.post(
        "/api/session/cookies",
        json={"token": "tok-2", "cookies": []},
        headers={"Origin": "http://localhost:5173"},
         timeout=10.0,
    )
    assert resp.status_code == 403
    assert resp.json()["detail"] == "token mismatch"
    assert settings_mgr.get().cookie_bridge_token == "tok-1"


async def test_installed_extension_origin_can_still_repair_a_mismatch(client):
    """The deadlock the re-pair path exists for stays fixed: a token mismatch
    is recoverable BY THE INSTALLED extension, and only by it."""
    from routers import cookie_bridge as cb

    await _pair_with_token(client, "tok-1")
    resp = await client.post(
        "/api/session/cookies",
        json={"token": "tok-2", "cookies": []},
        headers={"Origin": INSTALLED_ORIGIN},
         timeout=10.0,
    )
    assert resp.status_code == 200, resp.text
    assert cb._paired_token() == "tok-2", "the extension's token is adopted"
    status = (await client.get("/api/session/cookies/status", timeout=10.0)).json()
    assert status["paired"] is True
    assert status["auto_install"]["installed"] is True
    assert status["auto_install"]["extension_id"] == INSTALLED_ORIGIN.rsplit("/", 1)[-1]


async def test_first_push_from_a_foreign_extension_cannot_claim_the_bridge(client):
    """Unpaired + foreign origin: the token must not be planted by a stranger
    while the installed extension has not yet spoken."""
    resp = await client.post(
        "/api/session/cookies",
        json={"token": "tok-1", "cookies": []},
        headers={"Origin": FOREIGN_ORIGIN},
         timeout=10.0,
    )
    assert resp.status_code == 403, resp.text
    assert settings_mgr.get().cookie_bridge_token == ""


async def test_first_push_from_the_installed_extension_pairs(client):
    resp = await client.post(
        "/api/session/cookies",
        json={"token": "tok-1", "cookies": []},
        headers={"Origin": INSTALLED_ORIGIN},
         timeout=10.0,
    )
    assert resp.status_code == 200, resp.text
    assert settings_mgr.get().cookie_bridge_token == "tok-1"


async def test_first_push_from_a_loopback_caller_without_origin_pairs(client):
    """The app's own pairing path (no Origin header) is unchanged."""
    resp = await client.post(
        "/api/session/cookies",
        json={"token": "tok-1", "cookies": []},
         timeout=10.0,
    )
    assert resp.status_code == 200, resp.text
    assert settings_mgr.get().cookie_bridge_token == "tok-1"


# --- /pull: the data behind the token stays gated --------------------------

async def test_pull_still_requires_the_token(client):
    await client.post(
        "/api/session/cookies",
        json={
            "token": "tok-1",
            "cookies": [{
                "name": "auth_token", "value": "v", "domain": "kick.com",
                "path": "/", "secure": True, "httpOnly": True,
            }],
        },
         timeout=10.0,
    )
    resp = await client.get(
        "/api/session/cookies/pull",
        params={"platform": "kick"},
        headers={"Origin": INSTALLED_ORIGIN},
         timeout=10.0,
    )
    assert resp.status_code == 403
    assert resp.json()["detail"] == "invalid or missing bridge token"

    ok = await client.get(
        "/api/session/cookies/pull",
        params={"platform": "kick"},
        headers={
            "Origin": INSTALLED_ORIGIN,
            "X-Cookie-Bridge-Token": "tok-1",
        },
         timeout=10.0,
    )
    assert ok.status_code == 200, ok.text
    assert "auth_token" in ok.text