"""Feature registry — derived view over plugin_registry for legacy feature ids.

The legacy ``features`` map is only an INPUT to plugin_registry's tolerant
migration; it is never a second source of truth. Every read resolves through
plugin_registry, so the two maps cannot disagree (measured 2026-11-25: fresh
settings gave features live-preview=false / live-captions=true beside plugins
live-preview=true / live-subtitles=false).
"""
from __future__ import annotations

from typing import Dict, List

from services import plugin_registry as _pr

# Legacy feature id -> the plugin that OWNS it. The plugin's stored toggle is
# the only truth for these three ids.
FEATURE_TO_PLUGIN: Dict[str, str] = {
    "transcribe-vod": "transcribe",
    "live-captions": "live-subtitles",
    "live-preview": "live-preview",
}
# link-download and live-chat are ALWAYS_ON in plugin_registry and have no
# toggle, so these legacy ids resolve TRUE regardless of what a stale
# "features" map says.
ALWAYS_ON_FEATURES = {"core-download", "chat-live"}
_ALL_IDS = set(FEATURE_TO_PLUGIN) | ALWAYS_ON_FEATURES

# Display-copy lookup for the two always-on ids: their words differ from the
# ALWAYS_ON catalog entries ("link-download", "live-chat"). Only the blurb is
# read here; the enabled value is True by construction, never stored.
_ALWAYS_ON_SOURCE = {"core-download": "link-download", "chat-live": "live-chat"}


def _cost(plugin: _pr.PluginDef) -> str:
    return "heavy" if (plugin.disk_mb or plugin.vram_mb or plugin.ram_mb) else "light"


def get_manifest() -> List[Dict]:
    """Legacy feature rows for /api/settings/features, derived from PLUGINS.

    Shape (id, cost, defaultEnabled, description) is unchanged; the VALUES
    now come from the plugin catalog, not a hand-maintained second manifest.
    """
    by_id = {p.id: p for p in _pr.PLUGINS}
    always = {a["id"]: a for a in _pr.ALWAYS_ON}
    defaults = _pr.defaults()
    rows: List[Dict] = []
    for fid in sorted(_ALL_IDS):
        if fid in FEATURE_TO_PLUGIN:
            plugin = by_id[FEATURE_TO_PLUGIN[fid]]
            rows.append({
                "id": fid,
                "cost": _cost(plugin),
                "defaultEnabled": bool(defaults.get(plugin.settingsKey, plugin.defaultOn)),
                "description": plugin.blurb,
            })
        else:
            rows.append({
                "id": fid,
                "cost": "light",
                "defaultEnabled": True,
                "description": always[_ALWAYS_ON_SOURCE[fid]]["blurb"],
            })
    return rows


def get_defaults() -> Dict[str, bool]:
    defaults = _pr.defaults()
    by_id = {p.id: p for p in _pr.PLUGINS}
    out = {
        fid: bool(defaults.get(by_id[pid].settingsKey, by_id[pid].defaultOn))
        for fid, pid in FEATURE_TO_PLUGIN.items()
    }
    out.update({fid: True for fid in ALWAYS_ON_FEATURES})
    return out


def get_enabled_map() -> Dict[str, bool]:
    """Current legacy feature map — the plugin map, no separate resolution."""
    enabled = _pr.enabled_map()
    out = {fid: bool(enabled.get(pid, False)) for fid, pid in FEATURE_TO_PLUGIN.items()}
    out.update({fid: True for fid in ALWAYS_ON_FEATURES})
    return out


def is_enabled(feature_id: str) -> bool:
    return bool(get_enabled_map().get(feature_id, False))


def is_heavy(feature_id: str) -> bool:
    pid = FEATURE_TO_PLUGIN.get(feature_id)
    if pid is None:
        return False
    plugin = next((p for p in _pr.PLUGINS if p.id == pid), None)
    return bool(plugin is not None and _cost(plugin) == "heavy")


def all_heavy_disabled() -> bool:
    return all(
        not on for fid, on in get_enabled_map().items() if is_heavy(fid)
    )


def _feature_keys(updates: Dict[str, bool]) -> tuple[Dict[str, bool], Dict[str, bool]]:
    """Split a feature toggle into the legacy map and the plugin map.

    A feature that a plugin owns MUST be written where the app reads it:
    ``plugins["plugin_<id>"]``. Writing only "features" would leave the plugin
    screen showing the old state (and the reader trusting the plugin key), so
    the same click would appear to do nothing.
    """
    legacy: Dict[str, bool] = {}
    plugin: Dict[str, bool] = {}
    for fid, val in updates.items():
        key = _pr.feature_settings_key(fid)
        if key is None:
            legacy[fid] = bool(val)
        else:
            plugin[key] = bool(val)
    return legacy, plugin


def set_feature(feature_id: str, enabled: bool) -> Dict[str, bool]:
    return set_features_bulk({feature_id: enabled})


def set_features_bulk(updates: Dict[str, bool]) -> Dict[str, bool]:
    for fid in updates:
        if fid not in _ALL_IDS:
            raise ValueError(f"unknown feature {fid}")
    from deps import settings_mgr

    legacy, plugin = _feature_keys(updates)
    s = settings_mgr.get()
    current = dict(getattr(s, "features", None) or {})
    for fid, val in legacy.items():
        current[fid] = bool(val)
    patch: Dict[str, object] = {"features": current}
    if plugin:
        plugin_map = dict(getattr(s, "plugins", None) or {})
        plugin_map.update(plugin)
        patch["plugins"] = plugin_map
    # model_copy carries _vodrip_base, so the CAS merge attributes this edit
    # to us and a concurrent whole-object writer cannot revert either dict.
    settings_mgr.save(s.model_copy(update=patch))
    return get_enabled_map()
