
"""Cookie bridge routes — pairing + ingest from the local browser extension.

POST /api/session/cookies  {token, cookies:[...]}  — pairing happens on the
    first successful POST (any token becomes the paired token); later calls
    must present the same token or get 403. Returns 403 while the bridge is
    disabled (cookie_bridge_enabled setting).
GET  /api/session/cookies/pull?platform=&token=  — Netscape cookies.txt (text/plain)
    with only the keep-listed cookie names for that platform. Requires
    X-Cookie-Bridge-Token header or matching token query param and an
    enabled, paired bridge.
GET  /api/session/cookies/status — {paired, enabled, platforms:{platform:{count, lastGrabAt, expiredCount}},
    youtube_authenticated, youtube_gate_active, youtube_gate_remaining_sec} (the any-tab bot-gate banner polls
    these; youtube_authenticated distinguishes "no YouTube session configured" from "session rejected")
GET  /api/session/cookies/token  — the paired token (Settings diagnostics).
POST /api/session/cookies/enable|disable — kill switch (consent toggle).

Zero-window version reload (no browser window or tab ever):
GET  /api/extension/status — {ok, version (the app's staged copy), reloadTo
    (persisted directive or null), extensionId (always null — the cookie
    push payload carries no id)}. The extension's SW polls this on a 30s
    alarm and after content-script messages.
POST /api/extension/reload {to:<version>} — persist the reload directive
    (scripts/cookie_extension_auto_install.ps1 -ReloadOnly calls this after staging).
POST /api/extension/reload-done {version:<version>} — fresh-SW confirmation;
    clears the directive when the version matches the staged copy.
"""

import base64
import hashlib
import io
import json
import logging
import os
import re
import shutil
import struct
import subprocess
import sys
import threading
import time
import zipfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import PlainTextResponse

from fastapi.concurrency import run_in_threadpool
from deps import settings_mgr
from services import browser_cookie_cdp, browser_cookie_extract, cookie_store, hidden_spawn
from services.disk_hygiene import data_dir
from services.settings import _get_appdata_dir
from services.yt_gate import gate_remaining_sec

logger = logging.getLogger(__name__)
router = APIRouter(tags=["cookie-bridge"])

# Pairing is a first-writer-wins operation. Serialize the read/check/write
# sequence so concurrent extension posts cannot overwrite the owner token.
_PAIR_LOCK = threading.Lock()


def _installed_extension_id() -> str:
    """The id of the extension this app actually installed ('' when unknown).

    Two sources, both real install facts: the packed crx key (`_ext_id()`, the
    only id a `manifest.json` `key` install can have) and the id recorded from
    a push or a verified install (`_extension_origin()` of a request that
    talked to us, or the driver's report). An unpacked load gets a FOLDER
    -derived id the crx key cannot know, which is why the recorded one is a
    co-equal answer rather than a fallback.
    """
    recorded = str(_AUTO_INSTALL_STATE.get("extension_id") or "").strip().lower()
    packed = (_ext_id() or "").strip().lower()
    known = [i for i in (recorded, packed) if i]
    if not known:
        return ""
    if len(set(known)) == 1:
        return known[0]
    # Both facts are about the SAME install (the marker is written by a push
    # or a driver run for the extension the crx stages), so a disagreement
    # means one of them is stale. Prefer the recorded one: it was observed on
    # the wire, `_ext_id()` only describes a key that may never have shipped.
    return recorded


def _require_extension_origin(request: Request) -> str:
    """Allow the request through only if its Origin IS the installed extension.

    SECURITY BOUNDARY (SecurityReview finding, high). `GET /api/session/cookies
    /token` hands out the paired token, and that token is the ONLY gate on
    `GET /api/session/cookies/pull`, which serves keep-listed kick/youtube/
    twitch session cookies. Checking `_require_loopback` + the enabled flag
    alone let ANY chrome-extension:// origin read it — including an id belonging
    to some OTHER extension, which a web page cannot forge but a locally
    installed one can. The same un-anchored prefix also let any extension origin
    REPLACE the paired token through `_pair_token`.

    A browser sets `Origin: chrome-extension://<id>` and only sends it for the
    extension that id names, so comparing the id to the installed one is the
    real identity check. Returns the accepted id, or 403.

    When nothing is known about the installed extension (no crx staged AND no
    push/driver run yet) there is no identity to compare against, and refusing
    every push would make a first install un-pairable: the extension's own POST
    is what records the id. That one case is accepted, so a brand-new box still
    pairs; the id it presents is then the installed one for the rest of the
    install's life.
    """
    ext_id = _extension_origin(request)
    if not ext_id:
        raise HTTPException(status_code=403, detail="extension origin required")
    return _require_extension_origin_id(ext_id)


def _verified_ext_id(request: Request) -> Optional[str]:
    """The verified installed extension id this request carries, or None.

    An Origin that names the installed extension is returned (it may pair).
    An Origin naming a DIFFERENT extension is refused here — a `_pair_token`
    re-pair must not be reachable by an id this app never installed. A request
    with no extension Origin at all (the app's own loopback callers) is
    `None`, which keeps them pairing but never lets them re-pair.

    The refusal uses the route's existing "token mismatch" detail: that is the
    module's convention for a pairing attempt that may not change the paired
    token, and this is the same refusal for a different reason.
    """
    ext_id = _extension_origin(request)
    if not ext_id:
        return None
    try:
        return _require_extension_origin_id(ext_id)
    except HTTPException as exc:
        raise HTTPException(status_code=exc.status_code, detail="token mismatch") from exc


def _require_extension_origin_id(ext_id: str) -> str:
    installed = _installed_extension_id()
    if not installed:
        # No install recorded anywhere yet (no staged crx AND no push/driver
        # run): the push itself is what records the id, so accept it — see
        # `_require_extension_origin`.
        return ext_id
    if ext_id != installed:
        logger.warning(
            "cookie bridge refused foreign extension origin=%s installed=%s",
            ext_id,
            installed,
        )
        raise HTTPException(status_code=403, detail="unknown extension origin")
    return ext_id


def _require_platform(platform: str) -> str:
    p = (platform or "").strip().lower()
    if p not in cookie_store.PLATFORMS:
        raise HTTPException(
            status_code=400,
            detail=f"platform must be one of {cookie_store.PLATFORMS}",
        )
    return p


def _paired_token() -> str:
    return (settings_mgr.get().cookie_bridge_token or "").strip()

_LOOPBACK_CLIENT_HOSTS = frozenset({"127.0.0.1", "::1"})
_LOOPBACK_HOST_NAMES = frozenset({"127.0.0.1", "localhost", "::1", "[::1]"})


def _require_loopback(request: Request) -> None:
    """Reject non-loopback clients — cookie bridge routes are local-only.

    Requires the TCP client address and the Host header to both indicate
    loopback, blocking rebinding/proxy paths while preserving the installed
    extension talking to http://127.0.0.1:7897.
    """
    client_host = (request.client.host if request.client else "") or ""
    if client_host not in _LOOPBACK_CLIENT_HOSTS:
        raise HTTPException(status_code=403, detail="loopback clients only")
    host = (request.headers.get("host") or "").split(":", 1)[0].strip().lower()
    if host not in _LOOPBACK_HOST_NAMES:
        raise HTTPException(status_code=403, detail="loopback host required")


def _extension_origin(request: Request) -> str:
    """Extension id from the request's Origin, or '' when it is not one.

    THE PAIRING DEADLOCK THIS BREAKS (measured 2026-10-20): the extension keeps
    a token in chrome.storage.local that it generates on first run; the backend
    keeps its own in settings. When they differ, every POST /api/session/cookies
    is 403 "token mismatch", and the extension's recovery path — GET
    /api/session/cookies/token to adopt the backend's — was behind the SAME
    token check, so it answered 403 forever too. Access logs showed the loop
    repeating every ~30 s: `GET /token 403`, `POST /cookies 403`, with the
    cookie store never receiving a single extension push. The bridge reported
    `paired: true` the whole time (a CDP import had set the token), which is why
    this looked like a working install.

    A web page cannot forge `Origin: chrome-extension://<id>` — the browser sets
    it — so a request carrying one IS an extension, and re-pairing to the token
    it presents is safe. Local processes could forge the header, but they can
    already read settings.json where the token lives, so this does not widen the
    trust boundary; it only stops a legitimate extension from being locked out.
    """
    origin = (request.headers.get("origin") or "").strip().lower()
    prefix = "chrome-extension://"
    if not origin.startswith(prefix):
        return ""
    return origin[len(prefix):].strip("/")


def _require_bridge_auth(request: Request, token: Optional[str] = None) -> None:
    s = settings_mgr.get()
    if not s.cookie_bridge_enabled:
        raise HTTPException(status_code=403, detail="cookie bridge disabled")
    paired = _paired_token()
    if not paired:
        raise HTTPException(status_code=403, detail="cookie bridge not paired")
    supplied = (request.headers.get("X-Cookie-Bridge-Token") or token or "").strip()
    if not supplied or supplied != paired:
        raise HTTPException(status_code=403, detail="invalid or missing bridge token")


def _ext_crx_path() -> Path:
    override = os.environ.get("VODRIP_EXT_CRX", "").strip()
    if override:
        return Path(override)
    return _get_appdata_dir() / "cookie-extension" / "extension.crx"


def _ext_pem_path() -> Path:
    return _ext_crx_path().with_suffix(".pem")


_EXT_ID_ALPHABET = "abcdefghijklmnop"

# --- minimal DER helpers (stdlib only; crypto libs are not a declared dep) ---
# Enough to convert the chrome --pack-extension key (PKCS#8 "BEGIN PRIVATE KEY")
# or an SPKI "BEGIN PUBLIC KEY" into the SPKI DER the extension id is hashed
# over. Lengths use the definite form with long-form support (2048-bit RSA
# SPKI needs it).


def _der_read(data: bytes, start: int) -> tuple[int, bytes, int]:
    """(tag, content, next_offset) for one DER TLV."""
    tag = data[start]
    ln = data[start + 1]
    off = start + 2
    if ln & 0x80:
        n = ln & 0x7F
        ln = int.from_bytes(data[off:off + n], "big")
        off += n
    return tag, data[off:off + ln], off + ln


def _der_len(n: int) -> bytes:
    if n < 0x80:
        return bytes([n])
    raw = n.to_bytes((n.bit_length() + 7) // 8, "big")
    return bytes([0x80 | len(raw)]) + raw


def _der_tlv(tag: int, body: bytes) -> bytes:
    return bytes([tag]) + _der_len(len(body)) + body


_RSA_OID = bytes.fromhex("2a864886f70d010101")


def _pkcs8_to_spki(pkcs8: bytes) -> bytes:
    """Public-key SPKI DER for the RSA key inside a PKCS#8 private key."""
    _, outer, _ = _der_read(pkcs8, 0)        # SEQUENCE
    _, _, off = _der_read(outer, 0)          # INTEGER version
    _, _, off = _der_read(outer, off)        # AlgorithmIdentifier
    _, rsa_body, _ = _der_read(outer, off)   # OCTET STRING { RSAPrivateKey }
    _, seq_body, _ = _der_read(rsa_body, 0)  # SEQUENCE { version, n, e, ... }
    _, _, off = _der_read(seq_body, 0)       # INTEGER version
    _, n, off = _der_read(seq_body, off)     # INTEGER modulus
    _, e, _ = _der_read(seq_body, off)       # INTEGER public exponent
    spki_inner = _der_tlv(0x02, n) + _der_tlv(0x02, e)
    algo = _der_tlv(0x30, _der_tlv(0x06, _RSA_OID) + _der_tlv(0x05, b""))
    return _der_tlv(0x30, algo + _der_tlv(0x03, b"\x00" + _der_tlv(0x30, spki_inner)))


def _ext_id() -> str:
    """Extension id from the packed crx key: sha256(SPKI DER)[:16] -> a-p.

    Accepts either the SPKI pem chrome writes for public keys or the PKCS#8
    private key it actually writes ("BEGIN PRIVATE KEY") — the public half is
    derived with stdlib DER parsing.
    """
    try:
        pem = _ext_pem_path().read_text(encoding="utf-8")
    except OSError:
        return ""
    lines = [ln for ln in pem.splitlines() if ln and not ln.startswith("-----")]
    try:
        der = base64.b64decode("".join(lines))
    except Exception:
        return ""
    try:
        _, body, _ = _der_read(der, 0)
        first, _, _ = _der_read(body, 0)
        if first == 0x02:  # INTEGER → PKCS#8 private key
            der = _pkcs8_to_spki(der)
        elif first != 0x30:  # neither SPKI nor PKCS#8
            return ""
    except Exception:
        return ""
    digest = hashlib.sha256(der).digest()[:16]
    return "".join(
        _EXT_ID_ALPHABET[b >> 4] + _EXT_ID_ALPHABET[b & 0xF] for b in digest
    )


_ext_version_cache: dict[tuple[str, int], str] = {}


def _ext_version() -> str:
    """Extension version from the packed crx's embedded manifest (cached by mtime)."""
    crx = _ext_crx_path()
    try:
        st = crx.stat()
    except OSError:
        return ""
    key = (str(crx), st.st_mtime_ns)
    if key not in _ext_version_cache:
        version = ""
        try:
            raw = crx.read_bytes()
            # CRX2/CRX3 both embed a zip; its offset varies with the header,
            # so locate the local-file signature instead of parsing the header.
            zip_start = raw.find(b"PK\x03\x04", 12)
            if zip_start > 0:
                with zipfile.ZipFile(io.BytesIO(raw[zip_start:])) as zf:
                    manifest = json.loads(zf.read("manifest.json").decode("utf-8"))
                version = manifest.get("version") or ""
        except Exception:
            version = ""
        _ext_version_cache[key] = version
    return _ext_version_cache[key]


def _ext_bundled_version() -> str:
    """Version of the extension copy that is ACTUALLY LOADED, then of the
    copies the app ships — the target a live unpacked install should be
    reloaded to.

    Order matters and it used to be wrong: the staged folder under the app
    data dir (``_ext_src_dir()``) is the one Chrome has loaded, so it is the
    FIRST candidate. It came last-and-absent before, which made this function
    answer ``dist/``'s stale ``0.8.34`` while the browser was already running
    the staged ``0.8.35`` — and ``/api/extension/reload-done`` compares
    against this value, so a SUCCESSFUL reload was reported as a failure and
    the 90 s poll in ``cookie_extension_auto_install.ps1 -ReloadOnly``
    reported "reload directive not cleared" for a reload that had already
    happened.

    Then the packaged layouts: <install>/cookie-extension/src in a frozen
    onedir (what __main_launcher__._materialize_cookie_extension writes),
    dist/VOD-RIP/cookie-extension/src in dev (scripts/stage-cookie-extension.mjs),
    and finally the vendored source the release builds from.
    """
    candidates: list[Path] = []
    candidates.append(_ext_src_dir())
    if getattr(sys, "frozen", False):
        candidates.append(Path(sys.executable).resolve().parent / "cookie-extension" / "src")
    candidates.append(Path(__file__).resolve().parents[2] / "dist" / "VOD-RIP" / "cookie-extension" / "src")
    candidates.append(Path(__file__).resolve().parents[2] / "vendor" / "cookie-extension" / "src")
    for src in candidates:
        try:
            manifest = json.loads((src / "manifest.json").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        version = (manifest.get("version") or "").strip()
        if version:
            return version
    return ""


# --- zero-window version reload directive ----------------------------------
# Chrome does NOT hot-reload a loaded unpacked extension when its folder on
# disk changes; the SW must re-register first. The reload is directive-based
# and window-free: the caller (scripts/cookie_extension_auto_install.ps1 -ReloadOnly,
# after staging the new copy) POSTs /api/extension/reload {to:<version>};
# the extension's service worker polls this status endpoint on its 30s alarm
# (and on content-script messages) and chrome.runtime.reload()s ITSELF in
# place when the directive differs from its manifest version — no new tabs,
# no windows, no focus steal, extension id and permissions kept. The fresh
# SW then POSTs reload-done, which clears the directive; the caller polls
# until it clears as the proof that the new version is live.
_RELOAD_DIRECTIVE_FILE = "cookie-extension-reload.json"
_RELOAD_DIRECTIVE_LOCK = threading.Lock()


def _reload_directive_path() -> Path:
    """Persisted reload directive — sits with the other app state files in
    the data dir (same resolver the clip-events log uses)."""
    return data_dir() / _RELOAD_DIRECTIVE_FILE


def _read_reload_directive() -> Optional[str]:
    """Target version of a pending extension reload, or None."""
    try:
        with _RELOAD_DIRECTIVE_LOCK:
            raw = _reload_directive_path().read_text(encoding="utf-8")
        doc = json.loads(raw)
        to = (doc.get("to") or "").strip()
        return to or None
    except (OSError, ValueError):
        return None


def _write_reload_directive(to: str) -> None:
    path = _reload_directive_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    doc = {"to": to, "set_at": datetime.now(timezone.utc).isoformat()}
    with _RELOAD_DIRECTIVE_LOCK:
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(doc, ensure_ascii=False), encoding="utf-8")
        tmp.replace(path)


def _clear_reload_directive() -> None:
    try:
        with _RELOAD_DIRECTIVE_LOCK:
            _reload_directive_path().unlink(missing_ok=True)
    except OSError:
        logger.debug("cookie_bridge: swallowed in a best-effort path", exc_info=True)


# Signpost the user drops alongside the extension folder in the parent dir —
# "Show folder" opens the PARENT (cookie-extension/) so the user sees both the
# folder to drag and a note marking it.
_DRAG_NOTE_NAME = "drag this folder above.txt"
_DRAG_NOTE_TEXT = (
    "VOD.RIP-cookies is the folder to drag onto chrome://extensions "
    "(Developer mode ON).\n"
    "This note is just a reminder - drag the folder, not the note.\n"
)


def _ext_src_dir() -> Path:
    """Unpacked extension folder for drag-and-drop load (chrome://extensions).

    Named after the extension (not the packaging dir) so the user can
    recognize what they are dragging; lives next to the crx it was
    materialized from.
    """
    return _get_appdata_dir() / "cookie-extension" / "VOD.RIP-cookies"


def _materialize_ext_src() -> Path:
    """Extract the packed crx's zip payload into src/ (idempotent).

    Chrome's "load unpacked" accepts a folder, not a crx, so the settings
    install flow materializes the same bytes as a plain folder next to the
    crx. The zip payload starts at the first PK\\x03\\x04 signature (CRX2/3
    safe, mirrors _ext_version); zip-slip guarded; skips _metadata so the
    unpacked load never ships Chrome's own bookkeeping.
    """
    src = _ext_src_dir()
    manifest = src / "manifest.json"
    crx = _ext_crx_path()
    notes = src.parent / _DRAG_NOTE_NAME
    try:
        src.parent.mkdir(parents=True, exist_ok=True)
        if not notes.exists():
            notes.write_text(_DRAG_NOTE_TEXT, encoding="utf-8")
        if manifest.exists() and crx.exists() and crx.stat().st_mtime <= manifest.stat().st_mtime:
            _bundle_bg_if_module(src)
            return src
        raw = crx.read_bytes()
        zip_start = raw.find(b"PK\x03\x04", 12)
        if zip_start <= 0:
            return src
        src.mkdir(parents=True, exist_ok=True)
        with zipfile.ZipFile(io.BytesIO(raw[zip_start:])) as zf:
            for name in zf.namelist():
                if not name or name.startswith("_metadata/"):
                    continue
                target = src / name
                if not str(target.resolve()).startswith(str(src.resolve())):
                    continue
                if name.endswith("/"):
                    target.mkdir(parents=True, exist_ok=True)
                    continue
                target.parent.mkdir(parents=True, exist_ok=True)
                payload = zf.read(name)
                # NEVER truncate-write a file a loaded extension is serving:
                # a browser fetching background.js mid-write reads a partial
                # script and the SW registration dies with "Service worker
                # registration failed. Status code: 10" (kErrorNetwork).
                # Identical bytes are left alone; changed bytes land through
                # a temp file + os.replace, which is atomic on NTFS.
                try:
                    if target.read_bytes() == payload:
                        continue
                except OSError:
                    logger.debug("cookie_bridge: swallowed in a best-effort path", exc_info=True)
                tmp = target.with_name(f"{target.name}.{os.getpid()}.tmp")
                tmp.write_bytes(payload)
                os.replace(tmp, target)
        _bundle_bg_if_module(src)
        return src
    except (OSError, KeyError, zipfile.BadZipFile):
        return src


def _firefox_ext_src(src: Path) -> Path:
    """Materialize a Firefox-compatible variant of the unpacked extension.

    Firefox uses the bundled background page because its ``background.scripts``
    entries are classic scripts while this extension's background.js is ESM.
    The page already loads that module via ``background.html``.
    """
    try:
        manifest = json.loads((src / "manifest.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return src
    sw = (manifest.get("background") or {}).get("service_worker") or ""
    if not sw:
        return src
    dest = src.parent / f"{src.name}-firefox"
    out_manifest = dest / "manifest.json"
    if out_manifest.exists():
        return dest
    shutil.copytree(src, dest, dirs_exist_ok=True)
    try:
        m2 = json.loads(out_manifest.read_text(encoding="utf-8"))
        m2["background"] = {"page": "background.html"}
        m2["browser_specific_settings"] = {"gecko": {"id": "vodrip-cookies@vod.rip"}}
        out_manifest.write_text(json.dumps(m2, indent=2, ensure_ascii=False), encoding="utf-8")
    except (OSError, ValueError):
        shutil.rmtree(dest, ignore_errors=True)
        return src
    return dest


def _write_atomic(path: Path, data: bytes) -> None:
    """Replace *path* without ever exposing a partial file.

    A loaded unpacked extension is served straight off disk, so a truncate +
    write of background.js makes a browser that fetches it mid-write read a
    partial script — the service worker registration then fails with
    "Service worker registration failed. Status code: 10". Temp file +
    os.replace is atomic on NTFS (same volume, one directory).
    """
    try:
        if path.read_bytes() == data:
            return
    except OSError:
        logger.debug("cookie_bridge: swallowed in a best-effort path", exc_info=True)
    tmp = path.with_name(f"{path.name}.{os.getpid()}.tmp")
    tmp.write_bytes(data)
    os.replace(tmp, path)


def _bundle_bg_if_module(src: Path) -> None:
    """Rebundle an ESM extension background as a single classic script.

    Chrome 151 fails MV3 module service workers shipped by the packed crx
    (card shows "Service worker registration failed. Status code: 10" on the
    '"service_worker": "... .mjs"' line). Re-bundling to one plain
    background.js (no imports, no "type": "module") removes module loading
    from registration entirely. Idempotent: skips once the manifest is
    adjusted.

    The trigger is `"type": "module"`, NOT the file extension. This shipped
    with `"service_worker": "background.js"` + `"type": "module"`, and the
    old `sw.endswith(".mjs")` test skipped it — so the packed extension kept a
    module SW and Chrome 151+ answered exactly that registration failure on
    the owner's machine while the unpacked tree (Chromium 153) loaded fine.
    """
    try:
        manifest_path = src / "manifest.json"
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        bg = manifest.get("background") or {}
        sw = bg.get("service_worker") or ""
        if not sw or bg.get("type") != "module":
            return
        esbuild = Path(__file__).resolve().parents[2] / "node_modules" / "esbuild" / "bin" / "esbuild"
        if not esbuild.exists():
            return
        bg_src_path = src / sw
        # The four source patches that used to run here (badge race, SW guard,
        # notifications lastError, onMessage reply) are GONE: the vendored
        # source already carries every one of them, and re-applying them
        # mangled the script. Measured 2026-10-30: the notification patch took
        # the already-patched block and produced
        #   X [ERROR] Unexpected ")"   background.js:215:1
        # which is exactly the "background.js failed to parse" that shows up in
        # chrome://extensions next to the registration error. Only the bundle
        # remains, and it must build or this raises.
        # The bundle must not be written onto the file esbuild is reading, and
        # it must not collide with the module source name when that is already
        # `background.js` (this extension's case).
        out = src / ("background.bundle.js" if sw.endswith(".js") else sw[:-4] + ".js")
        hidden_spawn.run(
            ["node", str(esbuild), str(bg_src_path), "--bundle", "--format=iife", f"--outfile={out}"],
            check=True, capture_output=True, timeout=60,
        )
        manifest["background"]["service_worker"] = out.name
        manifest["background"].pop("type", None)
        _write_atomic(manifest_path, json.dumps(manifest, indent=2, ensure_ascii=False).encode("utf-8"))
    except (OSError, KeyError, ValueError, subprocess.SubprocessError) as exc:
        # Never silent: a failed rebundle leaves a module SW behind, which is
        # the very failure this function exists to prevent.
        logger.warning("extension rebundle skipped (%s): %s", src, exc)
        return


_BROWSER_RELS = {
    "chrome": r"Google\Chrome\Application\chrome.exe",
    "msedge": r"Microsoft\Edge\Application\msedge.exe",
    "brave": r"BraveSoftware\Brave-Browser\Application\brave.exe",
}
_EXT_MANAGER_URLS = {
    "chrome": "chrome://extensions/",
    "msedge": "edge://extensions/",
    "brave": "chrome://extensions/",
}


def _find_browser(name: str) -> Optional[Path]:
    """chromium-family browser path — Program Files, Program Files (x86), then PATH."""
    if os.name == "nt" and name in _BROWSER_RELS:
        for root in (
            Path(os.environ.get("ProgramFiles", r"C:\Program Files")),
            Path(os.environ.get("ProgramFiles(x86)", r"C:\Program Files (x86)")),
        ):
            candidate = root / _BROWSER_RELS[name]
            if candidate.is_file():
                return candidate
    return Path(shutil.which(name)) if shutil.which(name) else None


def _drive_extension_tab() -> Optional[tuple[str, str]]:
    """Open the extensions manager in a NEW tab of a RUNNING browser.

    Runs scripts/manual_extension_manager_tab.ps1, which picks a default-profile
    Chromium window (never another profile or incognito), brings it to the
    foreground WITHOUT changing a visible window's state (no restore, no
    ALT-tap), opens a NEW tab (Ctrl+T), and types the URL into the omnibox
    (Ctrl+L -> URL -> Enter) — no clipboard round-trip. A command-line launch
    cannot be used while the browser runs: chrome:// URLs are dropped by the
    process-singleton handoff and leave a stray blank tab (http(s) forward
    fine, chrome:// die). Keystrokes land in a brand-new tab, so the user's
    active tab is never touched.

    The ps1 is the authority on process existence: exit 1 is only emitted
    when NO Chromium browser process is running at all, so the caller may
    spawn a fresh instance. Any running process (even one without a visible
    window) yields exit 2 — bare-spawning then would feed the URL into the
    singleton, which drops it.

    Returns (browser_name, url) when the new tab was driven, ("none", None)
    when no browser is running at all (caller may spawn a fresh instance), or
    ("blocked", None) when a browser runs but its window could not be driven.
    """
    script = Path(__file__).resolve().parent.parent / "scripts" / "manual_extension_manager_tab.ps1"
    if not script.is_file():
        # Without the driver script we cannot know whether a browser process
        # is alive — refuse to spawn blind rather than risk the stray window.
        return ("blocked", None)
    try:
        proc = hidden_spawn.run(
            [
                "powershell",
                "-NoProfile",
                "-NonInteractive",
                "-ExecutionPolicy",
                "Bypass",
                "-File",
                str(script),
            ],
            capture_output=True,
            timeout=25,
        )
    except (OSError, subprocess.SubprocessError):
        return ("blocked", None)
    browser = (proc.stdout or b"").decode("utf-8", "replace").strip().lower()
    if proc.returncode == 0 and browser in _EXT_MANAGER_URLS:
        return (browser, _EXT_MANAGER_URLS[browser])
    if proc.returncode == 1:
        return ("none", None)
    return ("blocked", None)


def _open_extension_manager() -> dict:
    """MANUAL install: open extensions manager in a NEW tab (visible).

    When a Chromium browser is running, drive it with keystrokes (new tab
    first, then navigate — the active tab is never touched); when the ps1
    confirms NO browser process is running, spawn a fresh instance with the
    URL, which opens directly because there is no process singleton to drop
    it. A bare spawn is never attempted while a browser process may be
    alive — the ps1 reports exit 2 (blocked) for every process-without-a-
    driveable-window case, and the driver script being missing is treated as
    blocked, not as a license to spawn. This always targets the user's real
    browser exe — the app's own WebView2 cookie store is never involved.
    """
    driven = _drive_extension_tab()
    if driven:
        outcome, payload = driven
        if outcome == "blocked":
            return {"launched": False, "browser": None, "url": None, "blocked": True}
        if outcome != "none":
            return {"launched": True, "browser": outcome, "url": payload}
    for name, url in _EXT_MANAGER_URLS.items():
        path = _find_browser(name)
        if not path:
            continue
        try:
            hidden_spawn.Popen([str(path), url])
            return {"launched": True, "browser": name, "url": url}
        except OSError as exc:
            logger.debug("cookie extension manager launch failed (%s): %s", name, exc)
    return {"launched": False, "browser": None, "url": None}


@router.get("/api/extension/status")
async def extension_status():
    """Version + pending reload directive for the cookie extension's SW.

    ``version`` is the APP's own staged copy (the reload target);
    ``reloadTo`` is the persisted directive (null when none); ``extensionId``
    is always null — the SW's cookie push payload carries no id (postCookies
    posts {token, cookies} only), and a live unpacked install's id is not
    derivable server-side.
    """
    return {
        "ok": True,
        "version": _ext_bundled_version(),
        "reloadTo": _read_reload_directive(),
        "extensionId": None,
    }


@router.post("/api/extension/reload")
async def extension_reload(body: dict):
    """Arm a zero-window extension reload: persist a directive for version
    ``to`` that the extension's SW picks up on its next status poll and
    self-reloads into. Never opens a browser window or tab."""
    to = (body.get("to") or "").strip()
    if not to or len(to) > 64:
        raise HTTPException(status_code=422, detail="to (version string) required")
    _write_reload_directive(to)
    logger.info("cookie extension reload directive set -> %s", to)
    return {"ok": True}


@router.post("/api/extension/reload-done")
async def extension_reload_done(body: dict):
    """Fresh-SW confirmation: clears the directive when the reported version
    is the version the directive ASKED FOR (or, with no directive armed, when
    it is the loaded/staged copy). The SW only confirms after matching, so a
    clear IS the proof the new version is live.

    Comparing against ``_ext_bundled_version()`` alone was the bug: with a
    directive armed to a version that is staged in the app data folder but
    not yet rebuilt into ``dist/``, the fresh SW reported the RIGHT version
    and this handler refused to clear, so the caller's poll timed out and
    told the operator the reload failed after it had succeeded.
    """
    version = (body.get("version") or "").strip()
    target = _read_reload_directive()
    cleared = bool(version) and (
        version == target if target else version == _ext_bundled_version()
    )
    if cleared:
        _clear_reload_directive()
        logger.info("cookie extension reload confirmed at %s — directive cleared", version)
    return {"ok": True, "cleared": cleared}


# --- one-click auto-install (productized CookieInstallWorker flow) ----------
# The proven mechanism: drive the user's REAL Chrome profile entirely by UIA
# on a hidden window — spawn chrome --new-window chrome://extensions (reuses
# the RUNNING instance, never kills anything, so the user's session
# survives), alpha-0 the window (renderer stays live so UIA sees the page),
# click "Load unpacked" by automation id, drive the #32770 folder dialog by
# Win32 (WM_SETTEXT the "Pasta:" edit, Enter / "Selecionar pasta"), verify
# the extension card and capture its ID, close the hidden window. No CDP:
# Chrome 151 refuses --remote-debugging-port on the real profile (the old
# debug-instance mechanism failed with "browser did not expose the debug
# port"). The whole automation lives in scripts/cookie_extension_auto_install.ps1
# (BCL only — Add-Type P/Invoke + UIAutomation); the route here only spawns
# it in a background thread and mirrors its state in _AUTO_INSTALL_STATE.
# Windows-only in practice (the ps1 is the driver); on other platforms the
# route reports a clear error instead of failing blind.

# {state: idle|running|done|error, installed, extension_id, error,
#  started_at, finished_at} — mutated under _AUTO_INSTALL_LOCK.
_AUTO_INSTALL_LOCK = threading.Lock()
_AUTO_INSTALL_STATE = {
    "state": "idle",
    "installed": False,
    "extension_id": "",
    "extensions": {},
    "error": None,
    "started_at": None,
    "finished_at": None,
}

# --- install marker ----------------------------------------------------------
# The install fact used to live only in this process dict, so every restart
# forgot it: the route fell back to `_ext_id()` (the PACKED crx key, which is
# NOT the id Chrome assigns to an unpacked folder that carries no `key` in its
# manifest - measured 2026-10-20: installed `dhigalkfljfbfhakdbimadcamcmeimon`
# vs `_ext_id()` `gmdghhhegfcggalimbdaladmebaokcgd`), concluded "not
# installed", and re-ran the UIA driver on every boot.
_INSTALL_MARKER_NAME = "cookie-extension-install.json"


def _install_marker_path() -> Path:
    from services.settings import app_data_dir

    return app_data_dir() / _INSTALL_MARKER_NAME


def _write_install_marker() -> None:
    with _AUTO_INSTALL_LOCK:
        payload = {
            "installed": bool(_AUTO_INSTALL_STATE.get("installed")),
            "extension_id": str(_AUTO_INSTALL_STATE.get("extension_id") or ""),
            "finished_at": _AUTO_INSTALL_STATE.get("finished_at"),
        }
    try:
        path = _install_marker_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(payload), encoding="utf-8")
    except OSError:
        logger.debug("cookie install marker not written", exc_info=True)


def _load_install_marker() -> None:
    """Hydrate the install fact from the marker written by a verified install."""
    try:
        data = json.loads(_install_marker_path().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return
    if not isinstance(data, dict) or not data.get("installed"):
        return
    with _AUTO_INSTALL_LOCK:
        _AUTO_INSTALL_STATE["installed"] = True
        _AUTO_INSTALL_STATE["extension_id"] = str(data.get("extension_id") or "")
        _AUTO_INSTALL_STATE["finished_at"] = data.get("finished_at")


def _extension_is_loaded() -> bool:
    """Positive evidence the cookie extension is loaded in a live browser.

    A paired token is NOT that evidence. Measured 2026-10-20: status said
    ``paired: true, installed: false``, CDP's target list carried seven other
    extensions and NOT ours, and this route short-circuited on the token alone
    - so the UI was told "already installed" about an extension that had never
    been loaded, the owner was never offered the install, and the YouTube bot
    wall stayed up.

    Two facts can prove it: a completed install recorded in this process (or in
    the marker it writes), or an extension target visible over CDP. The CDP
    check is preferred whenever a browser answers, because a marker alone would
    keep claiming "installed" after the owner removed the extension; a browser
    that does not answer is "cannot prove it", and the marker is then the only
    evidence there is.
    """
    with _AUTO_INSTALL_LOCK:
        installed = bool(_AUTO_INSTALL_STATE.get("installed"))
        recorded = str(_AUTO_INSTALL_STATE.get("extension_id") or "")
    if installed:
        # The marker is written only by a driver run that verified the profile's
        # Secure Preferences, so it is positive evidence - and it has to be
        # trusted across restarts, because ABSENCE from CDP proves nothing: an
        # MV3 service worker is killed when idle and only re-registers on an
        # event (measured 2026-10-20: the extension's target was present right
        # after install and gone minutes later). "Not in the target list" is
        # therefore not "uninstalled", and clearing on it would reinstall on
        # every idle boot.
        return True
    try:
        from services.browser_cookie_cdp import extension_loaded
    except Exception:  # noqa: BLE001
        return False
    # An unpacked load gets an id derived from its FOLDER, so the recorded id is
    # the truth; `_ext_id()` (the packed crx key) only matches an install that
    # shipped a manifest `key`, which the staged folder does not.
    ids = [i for i in (recorded, _ext_id()) if i]
    return any(extension_loaded(cid) is True for cid in ids)


_load_install_marker()


def _extension_is_loaded() -> bool:
    """Positive evidence the cookie extension is loaded in a live browser.

    A paired token is NOT that evidence. Measured 2026-10-20: status said
    ``paired: true, installed: false``, CDP's target list carried seven other
    extensions and NOT ``_ext_id()``, and this route short-circuited on the
    token alone - so the UI was told "already installed" about an extension
    that had never been loaded, the owner was never offered the install, and
    the YouTube bot wall stayed up.

    ``installed`` in the mirrored worker state counts only when the driver
    actually finished; otherwise ask the browser itself (a loaded MV3 extension
    exposes its service-worker target). Unknown from CDP counts as "no
    evidence" so the driver runs - installing is idempotent.
    """
    with _AUTO_INSTALL_LOCK:
        if _AUTO_INSTALL_STATE.get("installed"):
            return True
    try:
        from services.browser_cookie_cdp import extension_loaded

        return extension_loaded(_ext_id()) is True
    except Exception:  # noqa: BLE001 - decide to install, never to crash
        return False


def _mark_auto_install_done() -> None:
    """Mirror the short-circuit verdict into the shared state.

    The already-paired and extension-active paths answer installed:true without
    running the driver. GET /status reports the raw worker fact and nothing
    else (deliberately — a paired token alone is not proof of a successful
    install), so without this mirror the status endpoint would keep reporting
    installed:false for a bridge the response body just called already
    installed. Both short-circuits below are positive evidence the extension
    is live: a paired token, or a fresh cookie push from the extension.
    """
    with _AUTO_INSTALL_LOCK:
        _AUTO_INSTALL_STATE["state"] = "done"
        _AUTO_INSTALL_STATE["installed"] = True
        _AUTO_INSTALL_STATE["finished_at"] = time.time()
    _write_install_marker()

def _ext_src_override() -> Optional[Path]:
    """Env override for the unpacked extension folder (mirrors VODRIP_EXT_CRX)."""
    override = os.environ.get("VODRIP_EXT_SRC", "").strip()
    return Path(override) if override else None

def _kick_overlay_src() -> Optional[Path]:
    """Locate the unpacked Kick Overlay shipped beside the application."""
    override = os.environ.get("VODRIP_KICK_OVERLAY_SRC", "").strip()
    candidates = [Path(override)] if override else []
    if getattr(sys, "frozen", False):
        meipass = getattr(sys, "_MEIPASS", "")
        if meipass:
            candidates.append(Path(meipass) / "kick-overlay")
        candidates.append(Path(sys.executable).resolve().parent / "kick-overlay")
    candidates.append(Path(__file__).resolve().parents[2] / "vendor" / "kick-overlay")
    for src in candidates:
        if src and (src / "manifest.json").is_file():
            return src
    return None


def _auto_install_script() -> Path:
    # Silent UIA driver (alpha-0 on-screen window, no focus steal, no visible typing).
    if getattr(sys, "frozen", False):
        meipass = getattr(sys, "_MEIPASS", "")
        if meipass:
            candidate = Path(meipass) / "scripts" / "cookie_extension_auto_install.ps1"
            if candidate.is_file():
                return candidate
        return Path(sys.executable).resolve().parent / "scripts" / "cookie_extension_auto_install.ps1"
    return Path(__file__).resolve().parent.parent / "scripts" / "cookie_extension_auto_install.ps1"


def _run_auto_install_script(browser: str, extension_dir: Path, port: int = 7897) -> dict:
    """Run scripts/cookie_extension_auto_install.ps1; parse the trailing JSON result line.

    The script prints human progress to stderr and exactly one JSON object as
    its final stdout line. Best-effort: any failure yields an error dict, never
    an exception (the caller reports a clean error string). ``port`` is the
    local API port (ps1 -DebugPort, the CLI-compat alias for the API base).
    """
    script = _auto_install_script()
    if not script.is_file():
        return {"ok": False, "installed": False, "error": "auto-install driver missing"}
    try:
        proc = hidden_spawn.run(
            [
                "powershell",
                "-NoProfile",
                "-NonInteractive",
                "-ExecutionPolicy",
                "Bypass",
                "-File",
                str(script),
                "-ExtensionDir",
                str(extension_dir),
                "-Browser",
                browser,
                "-DebugPort",
                str(port),
            ],
            capture_output=True,
            timeout=180,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        return {"ok": False, "installed": False, "error": f"install driver failed: {exc}"}
    out = (proc.stdout or b"").decode("utf-8", "replace")
    result: Optional[dict] = None
    for line in out.splitlines():
        line = line.strip()
        if line.startswith("{"):
            try:
                result = json.loads(line)
            except ValueError:
                continue
    if result is None:
        err = (proc.stderr or b"").decode("utf-8", "replace").strip().splitlines()
        tail = err[-1] if err else f"exit {proc.returncode}"
        return {"ok": False, "installed": False, "error": tail[-300:]}
    if not isinstance(result.get("ok"), bool):
        return {"ok": False, "installed": False, "error": "malformed install driver result"}
    return result


def _auto_install_worker(
    browser: str, extension_dir: Path, include_kick_overlay: bool = False
) -> None:
    """Install the cookie bridge and optionally the shipped Kick Overlay."""
    results: dict[str, dict] = {}
    try:
        results["cookie"] = _run_auto_install_script(browser, extension_dir)
        if include_kick_overlay:
            overlay = _kick_overlay_src()
            results["kick_overlay"] = (
                _run_auto_install_script(browser, overlay)
                if overlay
                else {"ok": False, "installed": False, "error": "Kick Overlay package missing"}
            )
    except Exception as exc:  # never let the thread die silently
        logger.exception("extension auto-install crashed")
        results.setdefault("cookie", {"ok": False, "installed": False})
        results["error"] = {"ok": False, "installed": False, "error": f"install crashed: {exc}"}
    failures = [res for res in results.values() if not res.get("ok")]
    ok = not failures and bool(results)
    error = next((res.get("error") for res in failures if res.get("error")), None)
    with _AUTO_INSTALL_LOCK:
        _AUTO_INSTALL_STATE["state"] = "done" if ok else "error"
        _AUTO_INSTALL_STATE["installed"] = ok and all(
            bool(res.get("installed")) for res in results.values()
        )
        _AUTO_INSTALL_STATE["extension_id"] = str(
            results.get("cookie", {}).get("extension_id") or _ext_id() or ""
        )
        _AUTO_INSTALL_STATE["extensions"] = {
            name: {
                "ok": bool(res.get("ok")),
                "installed": bool(res.get("installed")),
                "extension_id": str(res.get("extension_id") or ""),
            }
            for name, res in results.items()
            if name != "error"
        }
        _AUTO_INSTALL_STATE["error"] = error
        _AUTO_INSTALL_STATE["finished_at"] = time.time()
        logger.info("extension auto-install finished: %s", _AUTO_INSTALL_STATE["state"])
    _write_install_marker()
    # No browser is spawned to rouse the extension. A fresh install fires
    # chrome.runtime.onInstalled inside the extension, which pushes cookies
    # itself; the service worker needs no page renderer for that. The removed
    # _wake_extension_browser() spawned a hidden browser tab for the same
    # purpose and was measured dead on 2026-10-13: it looked the browser up by
    # PLATFORM name ("twitch"/"youtube"/"kick"), a key _find_browser does not
    # have (browsers are "chrome"/"msedge"/"brave"), so an instrumented
    # in-process run recorded subprocess.Popen calls == [] and the API log
    # holds 0 wake lines in 31,721 lines.
    if ok:
        with _AUTO_INSTALL_LOCK:
            _AUTO_INSTALL_STATE["state"] = "idle"


def _start_auto_install(
    browser: str, extension_dir: Path, include_kick_overlay: bool = False
) -> bool:
    """Mark running + spawn the requested extension installs."""
    with _AUTO_INSTALL_LOCK:
        if _AUTO_INSTALL_STATE["state"] == "running":
            return False
        _AUTO_INSTALL_STATE.update(
            state="running", installed=False, extension_id="", extensions={}, error=None,
            started_at=time.time(), finished_at=None,
        )
    args = (browser, extension_dir, True) if include_kick_overlay else (browser, extension_dir)
    threading.Thread(
        target=_auto_install_worker,
        args=args,
        daemon=True,
        name="cookie-auto-install",
    ).start()
    return True


@router.get("/api/session/cookies/extension/source")
async def session_cookies_extension_source():
    """Unpacked extension folder for the drag-and-drop install flow.

    ``extension_dir`` is the folder the user drags onto chrome://extensions
    (dev mode on); ``ready`` is false when no crx is installed yet.
    """
    src = _materialize_ext_src()
    return {
        "extension_dir": str(src),
        "ready": (src / "manifest.json").exists(),
        "version": _ext_version() or None,
    }


@router.post("/api/session/cookies/extension/open")
async def session_cookies_extension_open():
    """Open chrome://extensions in a NEW tab of the user's browser (never the active tab)."""
    return _open_extension_manager()


@router.post("/api/session/cookies/extension/reveal")
async def session_cookies_extension_reveal():
    """Open Explorer/finder at the cookie-extension folder — the user sees the
    VOD.RIP-cookies folder to drag PLUS the 'drag this folder above' note."""
    src = _materialize_ext_src()
    if not (src / "manifest.json").exists():
        raise HTTPException(status_code=404, detail="extension source not installed")
    parent = src.parent
    try:
        if os.name == "nt":
            os.startfile(str(parent))
        elif sys.platform == "darwin":
            hidden_spawn.Popen(["open", str(parent)])
        else:
            hidden_spawn.Popen(["xdg-open", str(parent)])
    except OSError as exc:
        raise HTTPException(status_code=500, detail=f"could not reveal folder: {exc}") from exc
    return {"ok": True, "extension_dir": str(parent)}


def _pair_token(token: str, ext_id: Optional[str]) -> None:
    """Accept `token` as the paired bridge token (blocking; runs off-loop).

    An extension can always re-pair itself (see `_extension_origin`): its token
    is the authoritative one for its own storage, and refusing it left the
    bridge stuck at 403 forever. A loopback caller cannot re-pair -- it has no
    extension origin -- so the 403 below is still the app's guard.

    `ext_id` is only ever a VERIFIED id (`_require_extension_origin` on the way
    in): an unknown chrome-extension:// origin is refused before it reaches
    here, so this re-pair cannot be moved by a foreign extension.
    """
    with _PAIR_LOCK:
        # Re-read inside the lock: the caller's settings_mgr.get() can be stale
        # when two extension profiles pair at the same time.
        paired = _paired_token()
        if not paired:
            s = settings_mgr.get()
            s.cookie_bridge_token = token
            settings_mgr.save(s)
            logger.info("cookie bridge paired (token set)")
            return
        if token == paired:
            return
        if not ext_id:
            raise HTTPException(status_code=403, detail="token mismatch")
        s = settings_mgr.get()
        s.cookie_bridge_token = token
        settings_mgr.save(s)
        logger.info("cookie bridge re-paired from extension origin=%s", ext_id)


def _set_bridge_enabled(enabled: bool) -> None:
    """Persist the bridge toggle (blocking file IO; runs off-loop)."""
    s = settings_mgr.get()
    s.cookie_bridge_enabled = enabled
    settings_mgr.save(s)


@router.post("/api/session/cookies/enable")
async def session_cookies_enable(request: Request):
    _require_loopback(request)
    await run_in_threadpool(_set_bridge_enabled, True)
    # No browser is spawned to rouse the extension, and none is needed: the
    # extension's service worker collects cookies itself (chrome.cookies.
    # getAll) and pushes on cookies.onChanged, on navigation of a
    # bridge-domain tab, on a 10-minute heartbeat alarm, and on a 30-s poll
    # of /api/extension/status — all measured live on 2026-10-13 with the
    # bridge paired and no rousing browser anywhere.
    #
    # The removed _wake_extension_browser() justified itself with "the page
    # script needs the renderer", but the cookie bridge injects no page
    # script at all: the manifest's only injected scripts are the Twitch clip
    # editor (twitch.tv/videos/*, clips.twitch.tv/create*), and the platform
    # root URLs it used to open match none of them. Its documented upgrade
    # paths are unavailable too: 9222 is not a CDP endpoint the app can use
    # (404 on /json/version and /json/list; the WebSocket handshake is
    # rejected 403 by the OMP browser-relay sharing the port), and a
    # CDP-capable fresh-profile Chrome carries neither the paired cookie
    # extension nor the cookies.
    #
    # Accepted trade-off: after a re-enable the next push can wait for the next
    # cookie change or the heartbeat (<=10 min). Closing that gap windowlessly
    # means having the SW push when its 30-s status poll sees the bridge
    # freshly enabled — an extension change, not a browser window.
    return {"enabled": True}


@router.post("/api/session/cookies/auto-install")
async def session_cookies_auto_install(body: Optional[dict] = None):
    """Install the cookie bridge and, when requested, the Kick Overlay."""
    include_kick_overlay = bool(body and body.get("include_kick_overlay"))
    if _paired_token() and not include_kick_overlay and _extension_is_loaded():
        _mark_auto_install_done()
        return {"ok": True, "installed": True, "alreadyInstalled": True, "state": "done"}
    # Extension running but bridge de-paired (token emptied while the extension
    # kept pushing): the extension re-pairs on its next cookie push (10-minute
    # heartbeat), so opening chrome://extensions now is pure noise. Skip the
    # driver when the last Twitch push is fresh — the frontend polls status and
    # proceeds once the pair lands. Best-effort: any parse error falls through
    # to the real installer.
    try:
        twitch = ((await run_in_threadpool(cookie_store.status)).get("twitch") or {})
        last_grab = (twitch.get("lastGrabAt") or "").strip()
        if last_grab:
            try:
                age = time.time() - datetime.fromisoformat(last_grab.replace("Z", "+00:00")).timestamp()
            except (ValueError, TypeError):
                age = float("inf")
            if age < 11 * 60 and not include_kick_overlay:
                _mark_auto_install_done()
                return {"ok": True, "installed": True, "alreadyInstalled": True, "state": "done"}
    except Exception:
        logger.debug("cookie_bridge: swallowed in a best-effort path", exc_info=True)
    with _AUTO_INSTALL_LOCK:
        if _AUTO_INSTALL_STATE["state"] == "running":
            return {"ok": True, "started": False, "alreadyRunning": True, "state": "running"}
    src = _ext_src_override() or _materialize_ext_src()
    if not (src / "manifest.json").exists():
        return {
            "ok": False,
            "state": "error",
            "error": "cookie extension package not installed — restart the app to refresh it",
        }
    browser = next((n for n in ("chrome", "msedge", "brave") if _find_browser(n)), None)
    if not browser:
        return {"ok": False, "state": "error", "error": "no Chromium browser found"}
    if not _start_auto_install(browser, src, include_kick_overlay):
        return {"ok": True, "started": False, "alreadyRunning": True, "state": "running"}
    return {"ok": True, "started": True, "state": "running"}


def _youtube_authenticated() -> bool:
    """True when an authenticated YouTube session is wired up. Never raises."""
    try:
        from services.youtube_session import youtube_session_configured

        return bool(youtube_session_configured())
    except Exception:
        return False


@router.get("/api/session/cookies/keep")
async def session_cookies_keep(request: Request):
    """The cookie names the bridge accepts, per platform — the ONE source.

    The extension used to carry a hand-maintained mirror of KEEP_LISTS and the
    two drifted: the mirror still asked for Kick's 2024 spelling
    (`auth_token`/`g_session`) while the live site writes `kick_session` /
    `kick_session_id` / `session_token`, so the extension filtered away every
    Kick cookie and the bridge stored zero while the owner was logged in.
    The mirror stays only as an offline fallback; this endpoint is the truth.
    """
    _require_loopback(request)
    return {platform: sorted(names) for platform, names in cookie_store.KEEP_LISTS.items()}


@router.get("/api/session/cookies/status")
async def session_cookies_status(request: Request):
    _require_loopback(request)
    gate_sec = gate_remaining_sec()
    # Watchdog: detect a dead auto-install thread — if state is "running" for
    # >5 min and no live thread is found, the worker crashed without updating
    # state.  Reset to error so the frontend shows the stale error instead of
    # an infinite spinner.
    with _AUTO_INSTALL_LOCK:
        if (
            _AUTO_INSTALL_STATE["state"] == "running"
            and _AUTO_INSTALL_STATE.get("started_at")
            and (time.time() - _AUTO_INSTALL_STATE["started_at"]) > 300
        ):
            _AUTO_INSTALL_STATE["state"] = "error"
            _AUTO_INSTALL_STATE["installed"] = False
            _AUTO_INSTALL_STATE["extensions"] = {}
            _AUTO_INSTALL_STATE["error"] = (
                "auto-install thread died (no update for >5 min) — retry from Settings"
            )
            _AUTO_INSTALL_STATE["finished_at"] = time.time()
            logger.warning("cookie auto-install watchdog: thread stale, resetting to error")
    with _AUTO_INSTALL_LOCK:
        ai = dict(_AUTO_INSTALL_STATE)
    return {
        "paired": bool(_paired_token()),
        "enabled": bool(settings_mgr.get().cookie_bridge_enabled),
        "platforms": await run_in_threadpool(cookie_store.status),
        # YouTube bot-gate cooldown state — read-only mirror of yt_gate; the
        # any-tab banner polls these. Gating/freeze logic stays in yt_gate.
        "youtube_gate_active": gate_sec > 0,
        "youtube_gate_remaining_sec": gate_sec,
        # Is an AUTHENTICATED YouTube session actually wired up (manual cookie
        # file / bridge export / --cookies-from-browser)? The Settings section
        # needs this to tell "you never signed in" apart from "YouTube
        # rejected the session you have" — the two need different actions, and
        # guessing wrong is what made the age-gate failure look like a random
        # network error. An anonymous bootstrap jar does NOT count.
        "youtube_authenticated": _youtube_authenticated(),
        # One-click auto-install mirror — state: idle|running|done|error.
        "auto_install": {
            "state": ai["state"],
            # `installed` is the WORKER fact and nothing else. It used to be
            # `bool(ai["installed"]) or bool(_paired_token())`, so a paired
            # token made it permanently true: the extension was absent from
            # every browser profile on this box, the installer failed, and
            # this field still reported success. The frontend reads it as
            # "the install succeeded" (src/lib/cookieAutoInstall.ts:62), so a
            # failed install was indistinguishable from a working one and
            # nothing ever retried. Paired and ready are reported separately
            # because they are different facts.
            "installed": bool(ai["installed"]),
            "paired": bool(_paired_token()),
            "bridge_ready": bool(ai["installed"]) or bool(_paired_token()),
            "extension_id": ai["extension_id"] or _ext_id() or None,
            "error": ai["error"],
            "started_at": ai["started_at"],
            "finished_at": ai["finished_at"],
            "extensions": ai["extensions"],
        },
    }


@router.post("/api/session/cookies/disable")
async def session_cookies_disable(request: Request):
    _require_loopback(request)
    await run_in_threadpool(_set_bridge_enabled, False)
    return {"enabled": False}


@router.post("/api/session/cookies")
async def session_cookies_ingest(request: Request, body: dict):
    _require_loopback(request)
    current = settings_mgr.get()
    if not current.cookie_bridge_enabled:
        raise HTTPException(status_code=403, detail="cookie bridge disabled")
    token = (body.get("token") or "").strip()
    if not token:
        raise HTTPException(status_code=422, detail="token required")
    # Pairing is a blocking critical section: `_PAIR_LOCK` is a threading.Lock
    # and `settings_mgr.save` does a read + three-way merge + atomic replace
    # under a per-file OS lock (services/settings.py::save). Both used to run
    # inline here, so a pairing push parked every route behind file IO on the
    # event loop -- the same defect 23c600f9 fixed for the store itself. One
    # worker thread, one lock acquisition, exactly as before.
    await run_in_threadpool(_pair_token, token, _verified_ext_id(request))
    cookies = body.get("cookies")
    if not isinstance(cookies, list):
        raise HTTPException(status_code=422, detail="cookies must be a list")
    accepted, dropped = await run_in_threadpool(cookie_store.upsert_cookies, cookies)
    # A push that carried an extension Origin is the strongest install proof
    # there is: the extension IS loaded, it just talked to us. Record the id it
    # actually has (folder-derived for an unpacked load, and different from
    # _ext_id()) and persist it, so /extension/id and the auto-install
    # short-circuit stop guessing after the next restart.
    ext_id = _extension_origin(request)
    if ext_id:
        with _AUTO_INSTALL_LOCK:
            _AUTO_INSTALL_STATE["installed"] = True
            _AUTO_INSTALL_STATE["extension_id"] = ext_id
            _AUTO_INSTALL_STATE["state"] = "idle"
            _AUTO_INSTALL_STATE["finished_at"] = time.time()
            _AUTO_INSTALL_STATE["error"] = None
        _write_install_marker()
    return {"ok": True, "accepted": accepted, "dropped": dropped}


@router.get("/api/session/cookies/pull")
async def session_cookies_pull(request: Request, platform: str, token: Optional[str] = None):
    _require_loopback(request)
    _require_bridge_auth(request, token)
    p = _require_platform(platform)
    return PlainTextResponse(
        await run_in_threadpool(cookie_store.pull_netscape, p),
        media_type="text/plain",
    )


@router.get("/api/session/cookies/token")
async def session_cookies_token(request: Request, token: Optional[str] = None):
    """Return the paired bridge token to the INSTALLED extension only.

    The token is the sole gate on /pull's keep-listed cookies, so it is served
    only to an Origin that matches this app's recorded extension id — see
    `_require_extension_origin` for the finding. It is NOT served to a bare
    loopback caller: Settings' diagnostics field reads settings.json directly
    and the extension's own POST is what pairs, so no honest caller needs it
    and the read would hand the cookie-store key to anything that already
    passed `_require_loopback`.
    """
    _require_loopback(request)
    ext_id = _require_extension_origin(request)
    if not settings_mgr.get().cookie_bridge_enabled:
        raise HTTPException(status_code=403, detail="cookie bridge disabled")
    logger.info("token endpoint served to extension origin=%s", ext_id)
    return {"token": _paired_token()}


@router.post("/api/session/cookies/clear")
async def session_cookies_clear(request: Request, token: Optional[str] = None):
    """Delete all stored bridge cookies (explicit revoke). Same auth as pull."""
    _require_loopback(request)
    _require_bridge_auth(request, token)
    cleared = await run_in_threadpool(cookie_store.clear)
    return {"cleared": cleared}


_BROWSER_USER_DATA = {
    "chrome": ("Google", "Chrome", "User Data"),
    "edge": ("Microsoft", "Edge", "User Data"),
    "brave": ("BraveSoftware", "Brave-Browser", "User Data"),
    "vivaldi": ("Vivaldi", "User Data"),
}


def _extract_browser_cookies(profile_dir: Optional[Path]) -> tuple[dict[str, list[dict]], str, str]:
    """Read this machine's Chromium cookies (blocking; runs off-loop).

    Returns `(cookies_by_platform, reason, source)`. An explicit
    `profile_dir` is honoured rather than silently answering from a different
    browser's DevTools port.
    """
    if profile_dir is not None:
        cookies, reason = browser_cookie_extract.extract_platform_cookies(profile_dir)
        return cookies, reason, "profile"
    # Preferred: ask a running browser over the DevTools Protocol. The browser
    # hands back plaintext, so this works on profiles whose file store is
    # app-bound encrypted (v20) or locked by the running browser - the two
    # reasons the on-disk reader returns nothing on a modern install. Measured
    # 2026-10-20: 26 youtube + 18 kick + 14 twitch cookies from a Chrome on
    # :9222 while its file store was unreadable.
    cookies, reason = browser_cookie_cdp.fetch_platform_cookies()
    if cookies:
        return cookies, reason, "cdp"
    file_cookies, file_reason = browser_cookie_extract.extract_platform_cookies(None)
    if file_cookies:
        return file_cookies, "", "profile"
    return cookies, reason or file_reason, "cdp"


@router.post("/api/session/cookies/import-browser")
async def session_cookies_import_browser(request: Request, body: Optional[dict] = None):
    """Import cookies straight from THIS machine's Chromium profile.

    Why this exists: the extension path needs the extension installed *and* a
    signed-in profile exported before a single cookie arrives - and
    ``installed: true`` does not mean ``platforms`` is non-empty (see
    AGENTS.md). A user who never installs anything gets no authenticated
    session at all, so the InnerTube ladder collapses to a single 360 rung.

    This path needs neither an extension nor an export: it reads the browser's
    own Cookies store, which is already signed in, decrypts it with the key in
    that profile's ``Local State``, and upserts into the same cookie_store the
    extension feeds. It is the same store, so every downstream consumer
    (yt-dlp, the InnerTube probe, the HLS mux) is unchanged.

    Loopback only. Returns COUNTS, never a cookie value or a name.
    """
    _require_loopback(request)
    # "Disabling blocks all cookie ingestion" is documented on the Settings
    # panel, and this is ingestion - honour the same switch as the bridge.
    if not getattr(settings_mgr.get(), "cookie_bridge_enabled", True):
        raise HTTPException(status_code=403, detail="cookie bridge disabled")
    body = body or {}
    browser = str(body.get("browser") or "").strip().lower()
    profile_dir = None
    if browser:
        parts = _BROWSER_USER_DATA.get(browser)
        if not parts:
            raise HTTPException(
                status_code=422,
                detail=f"unknown browser {browser!r}; expected one of {sorted(_BROWSER_USER_DATA)}",
            )
        local_appdata = os.environ.get("LOCALAPPDATA") or ""
        if not local_appdata:
            raise HTTPException(status_code=409, detail="LOCALAPPDATA is not set")
        # Only ever a path under the platform's own browser root: a caller
        # cannot point this at an arbitrary directory.
        candidate = Path(local_appdata).joinpath(*parts)
        if not candidate.is_dir():
            raise HTTPException(status_code=404, detail=f"{browser} user data not found")
        profile_dir = candidate

    # Reading the browser is blocking twice over: a SQLite read + DPAPI
    # decrypt of the profile store, or an HTTP round trip to a DevTools port
    # with its own timeouts. Off-loop, or a Settings click parks every route.
    cookies, reason, source = await run_in_threadpool(_extract_browser_cookies, profile_dir)
    if not cookies:
        return {
            "ok": False,
            "reason": reason or "no matching cookies",
            "platforms": {},
            "accepted": 0,
            "dropped": 0,
        }

    flat = [c for group in cookies.values() for c in group]
    accepted, dropped = await run_in_threadpool(cookie_store.upsert_cookies, flat)
    counts = await run_in_threadpool(cookie_store.counts)
    logger.info(
        "browser cookie import: accepted=%d dropped=%d platforms=%s",
        accepted,
        dropped,
        sorted(counts),
    )
    return {
        "ok": accepted > 0,
        "source": source,
        "reason": "" if accepted else (reason or "nothing accepted"),
        "platforms": counts,
        "accepted": accepted,
        "dropped": dropped,
    }
