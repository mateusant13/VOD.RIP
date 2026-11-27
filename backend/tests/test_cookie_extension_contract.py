"""The cookie extension and the backend must agree, and the shipped SW must
never be a module worker.

Two defects measured on 2026-10-30, each with its own arm below:

1. **The keep-lists drifted.** The extension carried a hand-maintained mirror
   of `cookie_store.KEEP_LISTS`; it still asked for Kick's 2024 spelling
   (`auth_token`, `g_session`) while the live site (measured over CDP,
   `Storage.getCookies`) sets `kick_session`, `kick_session_id` and
   `session_token`. The extension therefore filtered every Kick cookie to
   nothing and the bridge stored ZERO while the owner was logged in
   (`kick: {count: 0}` in /api/session/cookies/status). The backend is now the
   single source (GET /api/session/cookies/keep) and the JS mirror is only an
   offline fallback — so the fallback must still be a SUBSET of the truth, and
   the live names must be in it.

2. **A module service worker shipped.** `_bundle_bg_if_module` only rebundled
   when the file ended in `.mjs`; this extension declares
   `"service_worker": "background.js"` + `"type": "module"`, so the rebundle was
   skipped and Chrome 151+ failed the registration with "Service worker
   registration failed. Status code: 10".
"""
from __future__ import annotations

import json
import re
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]
JS_BRIDGE = REPO / "vendor" / "cookie-extension" / "src" / "modules" / "cookie_bridge.mjs"
MANIFEST = REPO / "vendor" / "cookie-extension" / "src" / "manifest.json"


def _fallback_keep_lists() -> dict[str, set[str]]:
    """Parse FALLBACK_KEEP_LISTS out of the extension module.

    Deliberately a tiny parser, not a JS engine: the file is a flat object of
    `platform: new Set([...])` and a test that cannot read it would silently
    pass on an empty dict.
    """
    text = JS_BRIDGE.read_text(encoding="utf-8")
    block = text.split("FALLBACK_KEEP_LISTS", 1)[1]
    out: dict[str, set[str]] = {}
    for platform, body in re.findall(
        r"(\w+):\s*new Set\(\[(.*?)\]\)", block, flags=re.S
    ):
        names = re.findall(r"'([^']+)'", body)
        out[platform] = set(names)
    return out


def test_the_live_kick_cookie_names_are_accepted():
    """The three names the site actually sets, measured over CDP, must survive."""
    from services import cookie_store

    kick = cookie_store.KEEP_LISTS["kick"]
    for name in ("kick_session", "kick_session_id", "session_token"):
        assert name in kick, name


def test_no_cloudflare_cookie_is_kept():
    """`cf_clearance` is bound to UA+IP; replaying it in a yt-dlp jar 403s."""
    from services import cookie_store

    for names in cookie_store.KEEP_LISTS.values():
        assert "cf_clearance" not in names


def test_the_js_fallback_mirror_never_claims_more_than_the_backend():
    """Fallback ⊆ backend: a name the backend would drop must not ship to it."""
    from services import cookie_store

    fallback = _fallback_keep_lists()
    assert set(fallback) == set(cookie_store.KEEP_LISTS), fallback.keys()
    for platform, names in fallback.items():
        unknown = names - set(cookie_store.KEEP_LISTS[platform])
        assert not unknown, f"{platform}: js mirror carries names the backend drops: {unknown}"


def test_every_js_fallback_platform_keeps_the_live_kick_names():
    """The offline path must still work for Kick (no backend needed to filter)."""
    fallback = _fallback_keep_lists()
    assert {"kick_session", "kick_session_id", "session_token"} <= fallback["kick"]


def test_the_crx_rebundle_triggers_on_type_module_not_on_the_extension(tmp_path):
    """A `background.js` module worker MUST be rebundled.

    This is the shipped shape (`service_worker: background.js`,
    `type: module`) that the old `sw.endswith(".mjs")` guard skipped.
    """
    esbuild = REPO / "node_modules" / "esbuild" / "bin" / "esbuild"
    if not esbuild.exists():
        # skip-until: 2026-12-15 needs node_modules/esbuild/bin/esbuild in this worktree (run npm ci)
        pytest.skip("esbuild missing — the rebundle cannot run here")

    from routers import cookie_bridge as cb

    src = tmp_path / "ext"
    (src / "modules").mkdir(parents=True)
    (src / "modules" / "dep.mjs").write_text("export const v = 'dep';\n", encoding="utf-8")
    (src / "background.js").write_text(
        "import { v } from './modules/dep.mjs';\nself.TAG = v;\n", encoding="utf-8"
    )
    (src / "manifest.json").write_text(
        json.dumps(
            {
                "manifest_version": 3,
                "name": "t",
                "version": "1.0",
                "background": {"service_worker": "background.js", "type": "module"},
            }
        ),
        encoding="utf-8",
    )

    cb._bundle_bg_if_module(src)

    manifest = json.loads((src / "manifest.json").read_text(encoding="utf-8"))
    background = manifest["background"]
    assert "type" not in background, background
    assert background["service_worker"] == "background.bundle.js", background
    bundle = (src / background["service_worker"]).read_text(encoding="utf-8")
    assert "import " not in bundle[:2000], "bundle still carries an import statement"
    assert "dep" in bundle, "the dependency was not inlined"
